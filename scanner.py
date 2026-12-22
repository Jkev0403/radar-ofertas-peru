import os
import re
import html
import json
import time
import sqlite3
from statistics import median
from urllib.parse import urljoin, urlparse, urlunparse
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

APP_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(APP_DIR, ".env"))
DB_PATH = os.path.join(APP_DIR, "data", "radar.db")

# Modo de ejecución: "rapido" (solo página 1, categorías calientes) o "profundo" (varias páginas)
SCAN_MODE = os.getenv("SCAN_MODE", "rapido").strip().lower()

# Solo volver a alertar el mismo producto si baja al menos 5% más
MIN_EXTRA_DROP_FOR_REALERT = 5.0

# ---------------------------------------------------------
# CONFIGURACIÓN DE TIENDAS Y CATEGORÍAS
# ---------------------------------------------------------
TARGETS = [
   # --- FALABELLA ---
{
    "store": "Falabella",
    "category": "Tecnología",
    "url": "https://www.falabella.com.pe/falabella-pe/category/cat40793/Tecnologia",
    "fast": True,
    "deep_pages": 8,
},
{
    "store": "Falabella",
    "category": "Descuentos CMR",
    "url": "https://www.falabella.com.pe/falabella-pe/collection/descuentos-cmr",
    "fast": True,
    "deep_pages": 8,
},
{
    "store": "Falabella",
    "category": "Perfumes",
    "url": "https://www.falabella.com.pe/falabella-pe/category/cat40727/Perfumes",
    "fast": False,
    "deep_pages": 8,
},
    # --- OECHSLE ---
    {
        "store": "Oechsle",
        "category": "Tecnología",
        "url": "https://www.oechsle.pe/tecnologia",
        "fast": True,
        "deep_pages": 8,
    },
    {
        "store": "Oechsle",
        "category": "Electrohogar",
        "url": "https://www.oechsle.pe/electrohogar",
        "fast": True,
        "deep_pages": 8,
    },
    {
        "store": "Oechsle",
        "category": "Perfumes",
        "url": "https://www.oechsle.pe/belleza-y-accesorios/perfumes",
        "fast": False,
        "deep_pages": 8,
    },
    # --- RIPLEY ---
    {
        "store": "Ripley",
        "category": "Tecnología",
        "url": "https://simple.ripley.com.pe/tecnologia",
        "fast": True,
        "deep_pages": 8,
    },
    # --- PLAZA VEA ---
    {
        "store": "Plaza Vea",
        "category": "Tecnología",
        "url": "https://www.plazavea.com.pe/tecnologia",
        "fast": True,
        "deep_pages": 8,
    },
    {
        "store": "Plaza Vea",
        "category": "Electrohogar",
        "url": "https://www.plazavea.com.pe/electrohogar",
        "fast": False,
        "deep_pages": 8,
    },
]

BUCKETS = [
    ("90%+", 90.0, 99.0, "🚨 90%+ (ERROR / LIQUIDACIÓN EXTREMA)"),
    ("80-89%", 80.0, 90.0, "🔥 80%–89%"),
    ("70-79%", 70.0, 80.0, "⚡ 70%–79%"),
    ("60-69%", 60.0, 70.0, "🏷️ 60%–69%"),
]


def get_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_alert_table():
    with get_db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL,
            seller TEXT,
            name TEXT NOT NULL,
            url TEXT UNIQUE,
            current_price REAL NOT NULL,
            reference_price REAL,
            availability TEXT DEFAULT 'Disponible',
            updated_at TEXT NOT NULL
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            price REAL NOT NULL,
            captured_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(id)
        )""")
        con.execute("""
        CREATE TABLE IF NOT EXISTS alert_log (
            url TEXT PRIMARY KEY,
            last_price REAL NOT NULL,
            alerted_at TEXT NOT NULL
        )""")
        cols = [r["name"] for r in con.execute("PRAGMA table_info(products)").fetchall()]
        if "seller" not in cols:
            con.execute("ALTER TABLE products ADD COLUMN seller TEXT")


def normalize_url(url: str) -> str:
    p = urlparse(url)
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", "", ""))


def clean_price(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if val > 0 else None
    text = str(value).replace("S/", "").replace(",", "").strip()
    match = re.search(r"\d+(?:\.\d+)?", text)
    if not match:
        return None
    val = float(match.group())
    return val if val > 0 else None


def clean_product_name(name: str) -> str:
    cleaned = re.sub(r"\s*[-–—]?\s*\d{1,2}\s*%\s*$", "", name or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—|")
    return cleaned[:140]


def pct_off(current, reference):
    if not reference or reference <= 0 or not current or current < 0 or current >= reference:
        return 0.0
    return round((1 - current / reference) * 100, 1)


def extract_badge_discount(text: str):
    m = re.search(r"-\s*(\d{1,2})\s*%", text)
    return float(m.group(1)) if m else None


def detect_seller(text: str, default_store: str):
    m = re.search(r"Vendido por\s+([A-Za-zÁÉÍÓÚñÑ0-9 .&-]{2,35})", text, re.IGNORECASE)
    return m.group(1).strip() if m else default_store


def notify_telegram(message: str, parse_mode: str | None = "HTML") -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("  [Telegram] Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID.")
        return False

    clipped = message[:3990] + "\n..." if len(message) > 4000 else message
    payload = {
        "chat_id": chat_id,
        "text": clipped,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=15,
        )
        if resp.status_code == 400 and parse_mode == "HTML":
            plain = re.sub(r"<[^>]+>", "", clipped)
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": plain[:4000],
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        print(f"  [Telegram error] {exc}")
        return False


def with_page_param(url, page_num):
    if page_num <= 1:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}page={page_num}"


def extract_prices_from_text(text: str):
    prices = []
    for match in re.finditer(r"S/\s*([\d,]+(?:\.\d{1,2})?)", text):
        start = max(0, match.start() - 22)
        end = min(len(text), match.end() + 22)
        context = text[start:end].lower()
        if any(bad in context for bad in ("cuota", "mes", "x ", "sin interés", "hasta", "ahorra")):
            continue
        val = clean_price(match.group(1))
        if val and 5 <= val <= 50000:
            prices.append(val)
    return sorted(set(prices))


# -------------------- PARSERS POR TIENDA --------------------

def extract_falabella_from_next_data(soup, base_url):
    found = []
    next_script = soup.find("script", id="__NEXT_DATA__")
    if not next_script or not next_script.string:
        return found
    try:
        data = json.loads(next_script.string)
    except json.JSONDecodeError:
        return found

    def walk(node):
        if isinstance(node, dict):
            name = node.get("displayName") or node.get("name")
            prices = node.get("prices")
            link = node.get("url")
            seller = node.get("sellerName") or "Falabella"
            if isinstance(name, str) and isinstance(prices, list) and isinstance(link, str):
                numeric = []
                ref_price = None
                curr_price = None
                for p in prices:
                    if not isinstance(p, dict):
                        continue
                    raw = p.get("price")
                    val = clean_price(raw[0] if isinstance(raw, list) and raw else raw)
                    if not val:
                        continue
                    numeric.append(val)
                    if p.get("crossed") is True:
                        ref_price = max(ref_price or 0, val)
                    else:
                        curr_price = min(curr_price, val) if curr_price else val
                if numeric:
                    if curr_price is None:
                        curr_price = min(numeric)
                    if ref_price is None and len(numeric) >= 2:
                        ref_price = max(numeric)
                    if ref_price and ref_price > curr_price:
                        found.append({
                            "name": clean_product_name(name),
                            "url": normalize_url(urljoin(base_url, link)),
                            "current_price": curr_price,
                            "reference_price": ref_price,
                            "seller": str(seller).strip()[:40],
                            "badge_discount": None,
                            "availability": "Disponible",
                        })
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


def parse_generic_cards(html_doc, base_url, store_name, href_selector, skip_urls=None):
    soup = BeautifulSoup(html_doc, "html.parser")
    found = []
    seen = set()
    skip_urls = skip_urls or set()

    links = soup.select(href_selector) if href_selector else soup.find_all("a", href=True)
    for link in links:
        href = link.get("href", "").strip()
        if not href or href.startswith("#") or "javascript:" in href:
            continue
        full_url = normalize_url(urljoin(base_url, href))
        if full_url in skip_urls or full_url in seen:
            continue

        card = link
        for _ in range(5):
            parent = card.parent
            if not parent:
                break
            if len(parent.find_all("a", href=True)) > 4:
                break
            card = parent

        text = card.get_text(" ", strip=True)
        if len(text) < 10 or len(text) > 1500:
            continue

        prices = extract_prices_from_text(text)
        if len(prices) >= 2:
            name_text = link.get_text(" ", strip=True)
            if len(name_text) < 4:
                parts = [p.strip() for p in re.split(r"S/\s*[\d,]+", text) if len(p.strip()) > 3]
                name_text = parts[0] if parts else text[:90]
            name_text = clean_product_name(name_text)

            seen.add(full_url)
            found.append({
                "name": name_text,
                "url": full_url,
                "current_price": prices[0],
                "reference_price": prices[-1],
                "seller": detect_seller(text, store_name),
                "badge_discount": extract_badge_discount(text),
                "availability": "Disponible",
            })
    return found


def parse_falabella_listing(html_doc, base_url):
    soup = BeautifulSoup(html_doc, "html.parser")
    items = extract_falabella_from_next_data(soup, base_url)
    if not items:
        items = parse_generic_cards(html_doc, base_url, "Falabella", 'a[href*="/product/"]')
    dedup = {it["url"]: it for it in items}
    return list(dedup.values())


def parse_ripley_listing(html_doc, base_url):
    items = parse_generic_cards(
        html_doc,
        base_url,
        "Ripley",
        'a[href*="/p/"], a[href*="/product/"], a[href*="ripley.com.pe"]',
    )
    filtered = [
        it for it in items
        if len(it["name"]) >= 6 and it["reference_price"] > it["current_price"]
    ]
    return filtered or items


def parse_oechsle_listing(html_doc, base_url):
    skip = {
        "https://www.oechsle.pe",
        "https://www.oechsle.pe/tecnologia",
        "https://www.oechsle.pe/electrohogar",
        "https://www.oechsle.pe/belleza-y-accesorios/perfumes",
    }
    return parse_generic_cards(html_doc, base_url, "Oechsle", 'a[href*="/p"]', skip_urls=skip)


def parse_plazavea_listing(html_doc, base_url):
    skip = {
        "https://www.plazavea.com.pe",
        "https://www.plazavea.com.pe/tecnologia",
        "https://www.plazavea.com.pe/electrohogar",
    }
    return parse_generic_cards(html_doc, base_url, "Plaza Vea", 'a[href*="/p"]', skip_urls=skip)


STORE_PARSERS = {
    "Falabella": parse_falabella_listing,
    "Ripley": parse_ripley_listing,
    "Oechsle": parse_oechsle_listing,
    "Plaza Vea": parse_plazavea_listing,
}


# -------------------- PRECIO REAL Y ALERTAS --------------------

def real_reference_price(con, product_id: int, listed_ref: float):
    rows = con.execute(
        "SELECT price FROM price_history WHERE product_id=? ORDER BY id DESC LIMIT 12",
        (product_id,),
    ).fetchall()
    hist = [r["price"] for r in rows if r["price"] and r["price"] > 0]
    if len(hist) >= 4:
        hist_anchor = median(hist)
        return min(listed_ref, hist_anchor * 1.25) if listed_ref else hist_anchor
    return listed_ref


def classify_bucket(discount: float):
    for label, low, high, title in BUCKETS:
        if low <= discount < high:
            return label, title
    return None, None


def save_and_evaluate(store, category, item, stats):
    url = item["url"]
    current = item["current_price"]
    listed_ref = item["reference_price"]
    seller = item.get("seller") or store
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    with get_db() as con:
        existing = con.execute("SELECT id FROM products WHERE url=?", (url,)).fetchone()
        if existing:
            pid = existing["id"]
            con.execute(
                "UPDATE products SET current_price=?, reference_price=?, seller=?, availability=?, updated_at=? WHERE id=?",
                (current, listed_ref, seller, item["availability"], now, pid),
            )
        else:
            cur = con.execute(
                """INSERT INTO products
                (store, seller, name, url, current_price, reference_price, availability, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (store, seller, item["name"], url, current, listed_ref, item["availability"], now),
            )
            pid = cur.lastrowid

        con.execute(
            "INSERT INTO price_history(product_id, price, captured_at) VALUES (?, ?, ?)",
            (pid, current, now),
        )

        ref_real = real_reference_price(con, pid, listed_ref)
        discount = pct_off(current, ref_real)
        if discount < 60.0 or discount >= 99.0:
            return None

        stats["candidates_60_plus"] += 1

        prev = con.execute("SELECT last_price FROM alert_log WHERE url=?", (url,)).fetchone()
        if prev:
            extra_drop = pct_off(current, prev["last_price"])
            if extra_drop < MIN_EXTRA_DROP_FOR_REALERT:
                stats["suppressed_repeat"] += 1
                return None

        bucket_label, bucket_title = classify_bucket(discount)
        if not bucket_label:
            return None

        result = {
            "store": store,
            "seller": seller,
            "category": category,
            "name": clean_product_name(item["name"]),
            "url": url,
            "current": current,
            "real_ref": ref_real,
            "listed_ref": listed_ref,
            "discount": discount,
            "badge": item.get("badge_discount"),
            "bucket": bucket_label,
            "bucket_title": bucket_title,
        }

        if discount >= 80.0:
            badge_txt = f" (Etiqueta web: -{int(result['badge'])}%)" if result["badge"] else ""
            seller_txt = f"Vendedor: {html.escape(seller)}" if seller.lower() != store.lower() else f"Vendido por {html.escape(store)}"
            msg = (
                f"<b>{html.escape(bucket_title)}</b> — <b>-{discount}%</b>{html.escape(badge_txt)}\n"
                f"🛍️ {html.escape(result['name'])}\n"
                f"🏬 {html.escape(store)} | {seller_txt} | {html.escape(category)}\n"
                f"💰 Ahora: <b>S/ {current:.2f}</b>\n"
                f"📉 Ref. real: S/ {ref_real:.2f} (Tachado: S/ {listed_ref:.2f})\n"
                f"🔗 <a href=\"{html.escape(url, quote=True)}\">Ver oferta</a>"
            )
            if notify_telegram(msg, parse_mode="HTML"):
                stats["alerts_80_plus"] += 1
                con.execute(
                    """INSERT INTO alert_log(url, last_price, alerted_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET last_price=excluded.last_price, alerted_at=excluded.alerted_at""",
                    (url, current, now),
                )
        return result


def send_digest_60_79(findings_by_bucket, stats):
    parts = ["📊 <b>RESUMEN RADAR PERÚ (60%–79% — PRECIO REAL)</b>"]
    urls_to_log = []

    for label in ("70-79%", "60-69%"):
        items = findings_by_bucket.get(label, [])
        if not items:
            continue
        title = html.escape(items[0]["bucket_title"])
        items.sort(key=lambda x: (x["discount"], x["real_ref"] - x["current"]), reverse=True)
        parts.append(f"\n<b>{title}</b> ({len(items)})")
        for it in items[:10]:
            name = html.escape(clean_product_name(it["name"])[:58])
            store = html.escape(it["store"])
            url = html.escape(it["url"], quote=True)
            parts.append(
                f"• [{store}] {name}\n"
                f"  S/ {it['current']:.2f} (ref S/ {it['real_ref']:.2f}, -{it['discount']:.1f}%) · "
                f"<a href=\"{url}\">Abrir</a>"
            )
            urls_to_log.append((it["url"], it["current"]))

    if not urls_to_log:
        print("  [Digest] Sin ofertas 60-79% nuevas para enviar.")
        return

    if notify_telegram("\n".join(parts), parse_mode="HTML"):
        stats["digest_sent"] = len(urls_to_log)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with get_db() as con:
            for u, price in urls_to_log:
                con.execute(
                    """INSERT INTO alert_log(url, last_price, alerted_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET last_price=excluded.last_price, alerted_at=excluded.alerted_at""",
                    (u, price, now),
                )


def fetch_page_html(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=35000)
    page.wait_for_timeout(3200)
    page.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.65)")
    page.wait_for_timeout(1500)
    return page.content()


def run_all():
    init_alert_table()
    active_targets = [t for t in TARGETS if (t.get("fast") if SCAN_MODE == "rapido" else True)]
    print(f"Iniciando escaneo en modo: {SCAN_MODE.upper()} ({len(active_targets)} categorías)")

    findings_by_bucket = {"90%+": [], "80-89%": [], "70-79%": [], "60-69%": []}
    stats = {
        "products_read": 0,
        "candidates_60_plus": 0,
        "suppressed_repeat": 0,
        "alerts_80_plus": 0,
        "digest_sent": 0,
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="es-PE",
        )
        page = context.new_page()

        for target in active_targets:
            store = target["store"]
            category = target["category"]
            url_base = target["url"]
            max_pages = 1 if SCAN_MODE == "rapido" else target.get("deep_pages", 4)

            parser = STORE_PARSERS.get(store)
            if not parser:
                continue

            prev_urls = None
            for num in range(1, max_pages + 1):
                page_url = with_page_param(url_base, num)
                print(f"\n[{SCAN_MODE.upper()}] {store} | {category} | Página {num}: {page_url}")
                try:
                    html_doc = fetch_page_html(page, page_url)
                except Exception as exc:
                    print(f"  -> Error abriendo página: {exc}")
                    break

                items = parser(html_doc, page_url)
                stats["products_read"] += len(items)
                print(f"  -> Productos leídos: {len(items)}")
                if not items:
                    break

                cur_urls = [x["url"] for x in items]
                if prev_urls is not None and cur_urls == prev_urls:
                    print("  -> Mismos productos que la página anterior. Fin.")
                    break
                prev_urls = cur_urls

                for item in items:
                    res = save_and_evaluate(store, category, item, stats)
                    if res:
                        findings_by_bucket[res["bucket"]].append(res)
                        print(f"     [{res['bucket']} | -{res['discount']}%] {res['name'][:50]} -> S/ {res['current']:.2f}")

                if num < max_pages:
                    time.sleep(2)

        browser.close()

    send_digest_60_79(findings_by_bucket, stats)
    print(
        "\nEscaneo completado. "
        f"Leídos={stats['products_read']} | Candidatos 60%+={stats['candidates_60_plus']} | "
        f"Repetidos omitidos={stats['suppressed_repeat']} | Alertas 80%+={stats['alerts_80_plus']} | "
        f"Digest items={stats['digest_sent']}"
    )


if __name__ == "__main__":
    run_all()
