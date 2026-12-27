import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

APP_TITLE = "Daruyab Iran API"
DB_PATH = os.getenv("DATABASE_PATH", "/tmp/daruyab.sqlite3")
SITE_BASE = "https://darukade.com"
ALLOWED_ORIGINS = [
    x.strip() for x in os.getenv(
        "ALLOWED_ORIGINS",
        "https://morteza3267.github.io"
    ).split(",") if x.strip()
]

app = FastAPI(title=APP_TITLE, version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["Content-Type"],
)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(db()) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_url TEXT NOT NULL,
                product_name TEXT NOT NULL,
                price_toman INTEGER,
                availability TEXT,
                captured_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_price_url_date
            ON price_history(product_url, captured_at)
        """)
        con.commit()


@app.on_event("startup")
def startup():
    init_db()


def clean_text(value):
    return re.sub(r"\\s+", " ", value or "").strip()


def normalize_digits(value):
    table = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return value.translate(table)


def normalize_price(value):
    if not value:
        return None
    digits = re.sub(r"[^0-9]", "", normalize_digits(value))
    return int(digits) if digits else None


def safe_product_url(href):
    if not href:
        return None
    from urllib.parse import urljoin
    absolute = urljoin(SITE_BASE, href)
    parsed = urlparse(absolute)
    if parsed.scheme != "https" or parsed.netloc.lower() not in ("darukade.com", "www.darukade.com"):
        return None
    if "/products/" not in parsed.path:
        return None
    return absolute


@app.get("/")
def root():
    return {"service": APP_TITLE, "status": "ok", "docs": "/docs"}


@app.get("/healthz")
def health():
    return {"status": "ok", "time": datetime.now(timezone.utc).isoformat()}


async def fetch_page(url):
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; DaruyabIran/0.1; +https://morteza3267.github.io/Daruyab-iran/)",
        "Accept": "text/html,application/xhtml+xml"
    }
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(18.0, connect=8.0),
        follow_redirects=True,
        headers=headers
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.text


def parse_cards(html):
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for link in soup.select('a[href*="/products/"]'):
        href = safe_product_url(link.get("href"))
        if not href:
            continue
        name = clean_text(link.get_text(" ", strip=True))
        if not name or len(name) < 3:
            continue
        container = link
        for _ in range(3):
            if container.parent:
                container = container.parent
        text = clean_text(container.get_text(" ", strip=True))
        match = re.search(
            r"([0-9۰-۹٠-٩][0-9۰-۹٠-٩,٬.]*)\\s*(تومان|ریال)",
            text
        )
        price = normalize_price(match.group(1)) if match else None
        if price is not None and match.group(2) == "ریال":
            price //= 10
        found[href] = {
            "name": name,
            "price_toman": price,
            "url": href,
            "availability": "unknown"
        }
    return list(found.values())


def record_prices(items):
    stamp = datetime.now(timezone.utc).isoformat()
    with closing(db()) as con:
        for item in items:
            if item.get("price_toman") is None:
                continue
            con.execute(
                """INSERT INTO price_history
                (product_url, product_name, price_toman, availability, captured_at)
                VALUES (?, ?, ?, ?, ?)""",
                (item["url"], item["name"], item["price_toman"], item["availability"], stamp)
            )
        con.commit()


@app.get("/api/search")
async def search_products(q: str = Query(min_length=2, max_length=100), page: int = Query(1, ge=1, le=100)):
    # The catalog's public product listing is used as the initial source.
    # Search URLs are deliberately not guessed: the official site must expose
    # a confirmed search endpoint before the API can claim complete search coverage.
    query = clean_text(q).casefold()
    candidates = []
    errors = []
    for url in (
        f"{SITE_BASE}/products?c=1&page={page}",
        f"{SITE_BASE}/products?c=2&page={page}",
    ):
        try:
            html = await fetch_page(url)
            candidates.extend(parse_cards(html))
        except Exception as exc:
            errors.append(type(exc).__name__)
    unique = {item["url"]: item for item in candidates}
    matches = [
        item for item in unique.values()
        if query in item["name"].casefold()
    ]
    if matches:
        record_prices(matches)
    return {
        "query": q,
        "page": page,
        "count": len(matches),
        "results": matches[:40],
        "source": SITE_BASE,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "notice": (
            "این نتایج از صفحات فهرست عمومی بررسی‌شده‌اند؛ "
            "جست‌وجوی سراسری همه صفحات هنوز تأیید نشده است."
        ),
        "source_errors": errors
    }


@app.get("/api/product")
async def product_detail(url: str = Query(min_length=10, max_length=500)):
    safe_url = safe_product_url(url)
    if not safe_url:
        raise HTTPException(status_code=400, detail="Only Darukade product URLs are allowed")
    try:
        html = await fetch_page(safe_url)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Could not read the Darukade product page")
    soup = BeautifulSoup(html, "html.parser")
    title = clean_text(soup.select_one("h1").get_text(" ", strip=True)) if soup.select_one("h1") else ""
    text = clean_text(soup.get_text(" ", strip=True))
    match = re.search(r"([0-9۰-۹٠-٩][0-9۰-۹٠-٩,٬.]*)\\s*(تومان|ریال)", text)
    price = normalize_price(match.group(1)) if match else None
    if price is not None and match.group(2) == "ریال":
        price //= 10
    if price is not None:
        with closing(db()) as con:
            con.execute(
                """INSERT INTO price_history
                (product_url, product_name, price_toman, availability, captured_at)
                VALUES (?, ?, ?, ?, ?)""",
                (safe_url, title or "محصول داروکده", price, "unknown", datetime.now(timezone.utc).isoformat())
            )
            con.commit()
    return {
        "name": title,
        "price_toman": price,
        "url": safe_url,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "availability": "unknown",
        "source": SITE_BASE
    }


@app.get("/api/history")
def price_history(url: str = Query(min_length=10, max_length=500)):
    safe_url = safe_product_url(url)
    if not safe_url:
        raise HTTPException(status_code=400, detail="Only Darukade product URLs are allowed")
    with closing(db()) as con:
        rows = con.execute(
            """SELECT product_name, price_toman, availability, captured_at
            FROM price_history WHERE product_url = ?
            ORDER BY captured_at DESC LIMIT 100""",
            (safe_url,)
        ).fetchall()
    return {"url": safe_url, "history": [dict(row) for row in rows]}


@app.get("/api/monitor/status")
def monitor_status():
    with closing(db()) as con:
        count = con.execute("SELECT COUNT(*) AS n FROM price_history").fetchone()["n"]
    return {
        "status": "history_ready",
        "observations": count,
        "scheduled_full_catalog_monitoring": False,
        "message": "پایش زمان‌بندی‌شده همه محصولات تا تأیید endpoint پایدار و منبع داده راه‌اندازی نشده است."
    }
