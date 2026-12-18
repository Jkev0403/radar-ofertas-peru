import os
import re
import json
import time
import sqlite3
from urllib.parse import urljoin
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

APP_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(APP_DIR, ".env"))
DB_PATH = os.path.join(APP_DIR, "data", "radar.db")

# ---------------------------------------------------------
# CONFIGURACIÓN: Categorías y umbral mínimo de 80%
# ---------------------------------------------------------
TARGETS = [
    {
        "store": "Falabella",
        "category": "Tecnología (80%+)",
        "url": "https://www.falabella.com.pe/falabella-pe/category/cat40793/Tecnologia",
        "min_discount": 80.0,
        "max_pages": None,
    },
    {
        "store": "Falabella",
        "category": "Perfumes (80%+)",
        "url": "https://www.falabella.com.pe/falabella-pe/category/cat40727/Perfumes",
        "min_discount": 80.0,
        "max_pages": None,
    },
    {
        "store": "Oechsle",
        "category": "Tecnología (80%+)",
        "url": "https://www.oechsle.pe/tecnologia",
        "min_discount": 80.0,
        "max_pages": None,
    },
    {
        "store": "Oechsle",
        "category": "Electrohogar (80%+)",
        "url": "https://www.oechsle.pe/electrohogar",
        "min_discount": 80.0,
        "max_pages": None,
    },
    {
        "store": "Oechsle",
        "category": "Perfumes (80%+)",
        "url": "https://www.oechsle.pe/belleza-y-accesorios/perfumes",
        "min_discount": 80.0,
        "max_pages": None,
    },
]

# Solo volver a alertar el mismo producto si baja al menos 5% más
MIN_EXTRA_DROP_FOR_REALERT = 5.0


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
            name TEXT NOT NULL,
            url TEXT,
            current_price REAL NOT NULL,
            reference_price REAL,
            availability TEXT DEFAULT 'Por verificar',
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


def pct_off(current, reference):
    if not reference or reference <= 0 or not current or current < 0:
        return 0.0
    if current >= reference:
        return 0.0
    return round((1 - current / reference) * 100, 1)


def notify_telegram(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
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


def extract_falabella_from_next_data(soup, base_url):
    """Intenta leer la lista de productos desde los datos internos __NEXT_DATA__."""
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
            if isinstance(name, str) and isinstance(prices, list) and isinstance(link, str):
                numeric_prices = []
                ref_price = None
                curr_price = None
                for p in prices:
                    if not isinstance(p, dict):
                        continue
                    raw = p.get("price")
                    val = clean_price(raw[0] if isinstance(raw, list) and raw else raw)
                    if not val:
                        continue
                    numeric_prices.append(val)
                    if p.get("crossed") is True:
                        ref_price = max(ref_price or 0, val)
                    else:
                        curr_price = min(curr_price, val) if curr_price else val

                if numeric_prices:
                    if curr_price is None:
                        curr_price = min(numeric_prices)
                    if ref_price is None and len(numeric_prices) >= 2:
                        ref_price = max(numeric_prices)

                    full_url = urljoin(base_url, link)
                    if ref_price and ref_price > curr_price:
                        found.append({
                            "name": name.strip(),
                            "url": full_url,
                            "current_price": curr_price,
                            "reference_price": ref_price,
                            "availability": "Disponible",
                        })
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


def extract_falabella_from_html(soup, base_url):
    """Respaldo: lee las tarjetas visibles buscando enlaces /product/ y precios S/."""
    found = []
    seen = set()

    for link in soup.select('a[href*="/product/"]'):
        href = link.get("href", "").strip()
        if not href:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen:
            continue

        card = link
        for _ in range(4):
            parent = card.parent
            if not parent:
                break
            if len(parent.select('a[href*="/product/"]')) > 2:
                break
            card = parent

        text = card.get_text(" ", strip=True)
        if len(text) > 1200:
            continue

        prices = []
        for match in re.finditer(r"S/\s*([\d,]+(?:\.\d{1,2})?)", text):
            start = max(0, match.start() - 18)
            end = min(len(text), match.end() + 18)
            context = text[start:end].lower()
            if any(bad in context for bad in ("cuota", "mes", "x ", "sin interés")):
                continue
            val = clean_price(match.group(1))
            if val and 10 <= val <= 50000:
                prices.append(val)

        unique_prices = sorted(set(prices))
        if len(unique_prices) >= 2:
            name_text = link.get_text(" ", strip=True) or "Producto Falabella"
            if len(name_text) < 4:
                name_text = text[:90]
            seen.add(full_url)
            found.append({
                "name": name_text[:140],
                "url": full_url,
                "current_price": unique_prices[0],
                "reference_price": unique_prices[-1],
                "availability": "Disponible",
            })

    return found


def parse_falabella_listing(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    items = extract_falabella_from_next_data(soup, base_url)
    if not items:
        items = extract_falabella_from_html(soup, base_url)

    dedup = {}
    for item in items:
        dedup[item["url"]] = item
    return list(dedup.values())


def parse_ripley_listing(html, base_url):
    """Ejemplo de extractor para Ripley basado en tarjetas de producto."""
    soup = BeautifulSoup(html, "html.parser")
    found = []
    seen = set()

    for link in soup.select('a[href*="/p/"], a[href*="/product/"]'):
        href = link.get("href", "").strip()
        if not href:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen:
            continue

        card = link
        for _ in range(4):
            parent = card.parent
            if not parent:
                break
            if len(parent.select('a[href*="/p/"], a[href*="/product/"]')) > 2:
                break
            card = parent

        text = card.get_text(" ", strip=True)
        if len(text) > 1200:
            continue

        prices = []
        for match in re.finditer(r"S/\s*([\d,]+(?:\.\d{1,2})?)", text):
            start = max(0, match.start() - 18)
            end = min(len(text), match.end() + 18)
            context = text[start:end].lower()
            if any(bad in context for bad in ("cuota", "mes", "sin interés")):
                continue
            val = clean_price(match.group(1))
            if val and 10 <= val <= 50000:
                prices.append(val)

        unique_prices = sorted(set(prices))
        if len(unique_prices) >= 2:
            name_text = link.get_text(" ", strip=True) or text[:90]
            seen.add(full_url)
            found.append({
                "name": name_text[:140],
                "url": full_url,
                "current_price": unique_prices[0],
                "reference_price": unique_prices[-1],
                "availability": "Disponible",
            })

    return found


def parse_oechsle_listing(html, base_url):
    """Extrae productos con precio actual y de referencia desde listados de Oechsle."""
    soup = BeautifulSoup(html, "html.parser")
    found = []
    seen = set()

    for link in soup.find_all("a", href=True):
        href = link.get("href", "").strip()
        if not href or href.startswith("#") or "javascript:" in href:
            continue

        full_url = urljoin(base_url, href)
        if "/p" not in full_url.lower() and "oechsle.pe/" not in full_url.lower():
            continue
        if full_url.rstrip("/") in {
            "https://www.oechsle.pe",
            "https://www.oechsle.pe/tecnologia",
            "https://www.oechsle.pe/electrohogar",
            "https://www.oechsle.pe/belleza-y-accesorios/perfumes",
        }:
            continue
        if full_url in seen:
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

        prices = []
        for match in re.finditer(r"S/\s*([\d,]+(?:\.\d{1,2})?)", text):
            start = max(0, match.start() - 22)
            end = min(len(text), match.end() + 22)
            context = text[start:end].lower()
            if any(bad in context for bad in ("cuota", "mes", "x ", "oh!", "sin interés", "hasta")):
                continue
            val = clean_price(match.group(1))
            if val and 10 <= val <= 50000:
                prices.append(val)

        unique_prices = sorted(set(prices))
        if len(unique_prices) >= 2:
            name_text = link.get_text(" ", strip=True)
            if len(name_text) < 4:
                parts = [p.strip() for p in re.split(r"S/\s*[\d,]+", text) if len(p.strip()) > 3]
                name_text = parts[0] if parts else text[:90]

            seen.add(full_url)
            found.append({
                "name": name_text[:140],
                "url": full_url,
                "current_price": unique_prices[0],
                "reference_price": unique_prices[-1],
                "availability": "Disponible",
            })

    return found


STORE_PARSERS = {
    "Falabella": parse_falabella_listing,
    "Ripley": parse_ripley_listing,
    "Oechsle": parse_oechsle_listing,
}


def fetch_page_html(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=35000)
    page.wait_for_timeout(4500)
    page.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.6)")
    page.wait_for_timeout(2000)
    return page.content()


def save_and_alert(store, category, item, min_discount):
    url = item["url"]
    current = item["current_price"]
    reference = item["reference_price"]
    discount = pct_off(current, reference)

    if discount >= 99.0:
        return False, discount, "Descartado (posible fallo de lectura >=99%)"

    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    with get_db() as con:
        existing = con.execute("SELECT id FROM products WHERE url=?", (url,)).fetchone()
        if existing:
            pid = existing["id"]
            con.execute(
                "UPDATE products SET current_price=?, reference_price=?, availability=?, updated_at=? WHERE id=?",
                (current, reference, item["availability"], now, pid),
            )
        else:
            cur = con.execute(
                """INSERT INTO products
                (store, name, url, current_price, reference_price, availability, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (store, item["name"], url, current, reference, item["availability"], now),
            )
            pid = cur.lastrowid

        con.execute(
            "INSERT INTO price_history(product_id, price, captured_at) VALUES (?, ?, ?)",
            (pid, current, now),
        )

        if discount < min_discount:
            return False, discount, "Bajo umbral (menor a 80%)"

        prev = con.execute("SELECT last_price FROM alert_log WHERE url=?", (url,)).fetchone()
        if prev:
            extra_drop = pct_off(current, prev["last_price"])
            if extra_drop < MIN_EXTRA_DROP_FOR_REALERT:
                return False, discount, "Ya alertado"

        etiqueta = "🚨 ERROR DE PRECIO / OFERTA 80%+"

        msg = (
            f"{etiqueta} ({discount}%)\n"
            f"Categoría: {category}\n"
            f"{item['name']}\n"
            f"Tienda: {store}\n"
            f"Precio actual: S/ {current:.2f}\n"
            f"Referencia: S/ {reference:.2f}\n"
            f"{url}"
        )
        ok = notify_telegram(msg)
        if ok:
            con.execute(
                """INSERT INTO alert_log(url, last_price, alerted_at)
                VALUES (?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET last_price=excluded.last_price, alerted_at=excluded.alerted_at""",
                (url, current, now),
            )
        return ok, discount, "Alertado" if ok else "Error Telegram"


def run_all():
    init_alert_table()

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

        for target in TARGETS:
            store = target["store"]
            url_base = target["url"]
            category = target["category"]
            min_disc = target["min_discount"]
            max_pages = target.get("max_pages", 1)

            if "PEGA_AQUI" in url_base:
                print(f"[OMITIDO] Falta pegar la URL real para {store} - {category}")
                continue

            parser = STORE_PARSERS.get(store)
            if not parser:
                print(f"[OMITIDO] Aún no existe parser para la tienda: {store}")
                continue

            max_cap = target.get("max_pages_cap", 25)
            prev_urls = None
            num = 0

            while True:
                num += 1
                if max_pages is not None and num > max_pages:
                    break
                if num > max_cap:
                    print(f"  -> Límite de seguridad alcanzado ({max_cap} páginas). Pasando a la siguiente categoría.")
                    break

                page_url = with_page_param(url_base, num)
                print(f"\n[ESCANEANDO] {store} | {category} | Página {num}: {page_url}")
                try:
                    html = fetch_page_html(page, page_url)
                except Exception as exc:
                    print(f"  -> Error abriendo página: {exc}")
                    break

                items = parser(html, page_url)
                current_urls = [x["url"] for x in items]
                print(f"  -> Productos leídos: {len(items)}")

                if not items:
                    print("  -> Página vacía o sin productos detectados. Fin de la categoría.")
                    break

                if prev_urls is not None and current_urls == prev_urls:
                    print("  -> Mismos productos que la página anterior (fin de paginación).")
                    break

                prev_urls = current_urls

                alertas = 0
                for item in items:
                    sent, disc, status = save_and_alert(store, category, item, min_disc)
                    if sent:
                        alertas += 1
                        print(f"     [ALERTA {disc}%] {item['name'][:60]} -> S/ {item['current_price']:.2f}")

                print(f"  -> Alertas 80%+ enviadas en esta página: {alertas}")
                time.sleep(4)

        browser.close()
    print("\nEscaneo completado.")


if __name__ == "__main__":
    run_all()
