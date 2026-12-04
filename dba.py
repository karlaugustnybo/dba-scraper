# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Byg og opdatér en lokal SQLite-database med annoncer fra DBA's kategorier.

    uv run dba.py --list                # vis hovedkategorier og deres id'er
    uv run dba.py --list 1.93.3215      # vis underkategorier (her: Computere)
    uv run dba.py --cat 2.93.3215.43    # tilføj en kategori; den hentes helt og opdateres derefter altid med
    uv run dba.py --full                # ugentligt: hent alt, opdatér priser, markér solgte
    uv run dba.py                       # hurtig opdatering: kun nye annoncer siden sidst

Kørslen dækker kategorierne i tabellen `categories` plus dem, der gives med --cat.

Begge kørsler henter bagefter beskrivelser for annoncer, der mangler en, så en
afbrudt kørsel kan bare startes igen.

Kilder: den uofficielle JSON-søgning bag dba.dk's søgeside og annoncesidernes
schema.org-data. Ingen af delene er en dokumenteret API og kan ændre sig.
"""

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

SEARCH_URL = "https://www.dba.dk/recommerce/forsale/search/api/search/SEARCH_ID_BAP_COMMON"
USER_AGENT = "Mozilla/5.0 (personal DBA search script)"
MAX_RESULTS = 2500  # DBA viser højst 50 sider à ~53; større søgninger deles op i prisintervaller
OVERLAP_S = 6 * 3600  # hurtig opdatering kigger lidt bag den nyeste kendte annonce

# DBA's kategori-id'er har niveauet forrest: 0.93 (hovedkategori), 1.93.3215 (underkategori),
# 2.93.3215.43 (produktkategori). Niveauet bestemmer søgeparameteren.
LEVELS = {"0": "category", "1": "sub_category", "2": "product_category"}
CATEGORY_ID = re.compile(r"[012](\.\d+)+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads (
    id          TEXT PRIMARY KEY,
    category    TEXT NOT NULL,      -- categories.id
    title       TEXT NOT NULL,
    price       INTEGER,            -- kr.; NULL hvis ingen pris
    location    TEXT,
    seller      TEXT,               -- 'privat' | 'forhandler'
    published   TEXT NOT NULL,      -- ISO-tid (UTC) fra DBA
    url         TEXT NOT NULL,
    description TEXT,               -- NULL = ikke hentet endnu
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    removed_at  TEXT                -- sat af --full når annoncen er væk fra DBA
);
CREATE INDEX IF NOT EXISTS ads_category_published ON ads (category, published);
CREATE TABLE IF NOT EXISTS categories (
    id           TEXT PRIMARY KEY,  -- DBA's kategori-id, fx '2.93.3215.43'
    name         TEXT NOT NULL,
    descriptions INTEGER NOT NULL DEFAULT 1  -- 0 = hent ikke beskrivelser (sparer requests)
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def get(url: str, tries: int = 4) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 404 or attempt == tries - 1:
                raise
            time.sleep(2**attempt * (5 if e.code == 429 else 1))
        except OSError:  # URLError, timeouts, "connection reset by peer"
            if attempt == tries - 1:
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def search_page(params: list[tuple[str, str]], page: int, sort: str = "PUBLISHED_DESC") -> dict:
    query = urllib.parse.urlencode([*params, ("sort", sort), ("page", str(page))])
    return json.loads(get(f"{SEARCH_URL}?{query}"))


def category_param(cat_id: str) -> tuple[str, str]:
    return (LEVELS[cat_id[0]], cat_id)


def category_node(cat_id: str | None) -> dict | None:
    """Kategorien med navn og underkategorier (`filter_items`) fra søgningens filtre.

    Uden id: en kunstig rod med hovedkategorierne. None hvis id'et ikke findes eller er tomt
    (DBA svarer på ukendte id'er med en tom kategori).
    """
    page = search_page([category_param(cat_id)] if cat_id else [], 1)
    roots = next(f["filter_items"] for f in page["filters"] if f["name"] == "category")
    if cat_id is None:
        return {"display_name": "DBA", "filter_items": roots}
    nodes = roots
    while nodes:
        for node in nodes:
            if node["value"] == cat_id:
                return node if node["hits"] else None
        nodes = next((n.get("filter_items", []) for n in nodes if n.get("selected")), [])
    return None


def match_count(page: dict) -> int:
    return page["metadata"]["result_size"]["match_count"]


def to_row(doc: dict, category: str) -> dict:
    return {
        "id": doc["id"],
        "category": category,
        "title": doc.get("heading", ""),
        "price": (doc.get("price") or {}).get("amount"),
        "location": doc.get("location"),
        "seller": "forhandler" if "retailer" in doc.get("flags", []) else "privat",
        "published": datetime.fromtimestamp(doc["timestamp"] / 1000, UTC).isoformat(timespec="seconds"),
        "url": doc["canonical_url"],
    }


def crawl(params: list[tuple[str, str]], category: str, pool: ThreadPoolExecutor) -> list[dict]:
    """Alle annoncer for en søgning, trods DBA's grænse på 50 sider.

    Op til 2 × MAX_RESULTS: læs både nyeste-først og ældste-først. Større: del op
    i landsdele, og kun hvis en landsdel stadig er for stor, i prisintervaller
    (som taber annoncer uden pris).
    """
    first = search_page(params, 1)
    count = match_count(first)
    keys = dict(params)

    if count > 2 * MAX_RESULTS and "location" not in keys:
        regions = [
            i["value"] for f in first["filters"] if f["name"] == "location" for i in f["filter_items"] if i["hits"]
        ]
        return [row for value in regions for row in crawl([*params, ("location", value)], category, pool)]

    if count > 2 * MAX_RESULTS:
        lo, hi = int(keys.get("price_from", 0)), int(keys.get("price_to", 0)) or 200_000
        if hi > lo:
            print(f"  {category}: deler op i priser; annoncer uden pris kan mangle", file=sys.stderr)
            base = [p for p in params if p[0] not in ("price_from", "price_to")]
            mid = (lo + hi) // 2
            return [
                *crawl([*base, ("price_from", str(lo)), ("price_to", str(mid))], category, pool),
                *crawl([*base, ("price_from", str(mid + 1)), ("price_to", str(hi))], category, pool),
            ]

    last = first["metadata"]["paging"]["last"]
    jobs = [(p, "PUBLISHED_DESC") for p in range(2, last + 1)]
    if count > MAX_RESULTS:
        jobs += [(p, "PUBLISHED_ASC") for p in range(1, last + 1)]
    rest = pool.map(lambda job: search_page(params, *job), jobs)
    return [to_row(d, category) for page in [first, *rest] for d in page["docs"]]


def recent(params: list[tuple[str, str]], category: str, since: str) -> list[dict]:
    """Nyeste annoncer først; stop ved første side, hvor alt er ældre end `since`."""
    rows: list[dict] = []
    for page in range(1, 51):
        data = search_page(params, page)
        batch = [to_row(d, category) for d in data["docs"]]
        rows += batch
        if not batch or all(r["published"] < since for r in batch) or page >= data["metadata"]["paging"]["last"]:
            break
    return rows


def upsert(db: sqlite3.Connection, rows: list[dict], seen_at: str) -> int:
    before = db.total_changes
    db.executemany(
        """INSERT INTO ads (id, category, title, price, location, seller, published, url, first_seen, last_seen)
           VALUES (:id, :category, :title, :price, :location, :seller, :published, :url, :seen, :seen)
           ON CONFLICT (id) DO UPDATE SET title = excluded.title, price = excluded.price,
               published = excluded.published, last_seen = excluded.last_seen, removed_at = NULL""",
        [{**r, "seen": seen_at} for r in rows],
    )
    return db.total_changes - before


LD_JSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL)


def description(url: str) -> str | None:
    """Beskrivelsen fra annoncesidens schema.org Product-data.

    '' hvis den mangler eller annoncen er væk; None ved netværksfejl, så næste kørsel prøver igen.
    """
    try:
        html = get(url)
    except urllib.error.HTTPError as e:
        return "" if e.code == 404 else None
    except OSError:
        return None
    for block in LD_JSON.findall(html):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Product":
            return data.get("description") or ""
    return ""


def fetch_descriptions(db: sqlite3.Connection, pool: ThreadPoolExecutor) -> None:
    todo = db.execute(
        "SELECT a.id, a.url FROM ads a JOIN categories c ON c.id = a.category"
        " WHERE a.description IS NULL AND a.removed_at IS NULL AND c.descriptions"
    ).fetchall()
    failed = 0
    for done, ((ad_id, _), text) in enumerate(zip(todo, pool.map(lambda r: description(r[1]), todo)), 1):
        if text is None:
            failed += 1
        else:
            db.execute("UPDATE ads SET description = ? WHERE id = ?", (text, ad_id))
        if done % 200 == 0 or done == len(todo):
            db.commit()
            print(f"\rbeskrivelser: {done}/{len(todo)}", end="", file=sys.stderr)
    if todo:
        print(f"\n{failed} fejlede; de prøves igen næste gang" if failed else "", file=sys.stderr)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--full", action="store_true", help="hent alle annoncer, opdatér priser og markér fjernede")
    p.add_argument("--cat", action="append", default=[], metavar="ID", help="tilføj kategori (kan gentages)")
    p.add_argument(
        "--list", nargs="?", const="", metavar="ID", help="vis underkategorier af ID (ellers hovedkategorier)"
    )
    p.add_argument("--db", default="dba.sqlite", help="databasefil (standard: dba.sqlite)")
    p.add_argument("--workers", type=int, default=8, help="samtidige requests (standard: 8)")
    p.add_argument("--no-details", action="store_true", help="spring beskrivelser over")
    args = p.parse_args()
    for cat_id in [*args.cat, *([args.list] if args.list else [])]:
        if not CATEGORY_ID.fullmatch(cat_id):
            p.error(f"ugyldigt kategori-id: {cat_id} (find id'er med --list)")

    if args.list is not None:
        node = category_node(args.list or None)
        if node is None:
            sys.exit(f"ukendt kategori: {args.list}")
        print(node["display_name"])
        for child in node.get("filter_items", []):
            print(f"  {child['value']:<16} {child['hits']:>8}  {child['display_name']}")
        return

    db = sqlite3.connect(args.db)
    db.executescript(SCHEMA)
    started = now()
    for cat_id in args.cat:
        node = category_node(cat_id)
        if node is None:
            sys.exit(f"ukendt kategori: {cat_id} (find id'er med --list)")
        db.execute("INSERT OR IGNORE INTO categories (id, name) VALUES (?, ?)", (cat_id, node["display_name"]))
    db.commit()
    cats = db.execute("SELECT id, name FROM categories ORDER BY id").fetchall()
    if not cats:
        sys.exit("ingen kategorier endnu; tilføj en med --cat ID (find id'er med --list)")

    with ThreadPoolExecutor(args.workers) as pool:
        for cat, name in cats:
            params = [category_param(cat)]
            (newest,) = db.execute("SELECT max(published) FROM ads WHERE category = ?", (cat,)).fetchone()
            full = args.full or newest is None  # en ny kategori hentes altid helt
            if full:
                rows = crawl(params, cat, pool)
            else:
                since = datetime.fromtimestamp(datetime.fromisoformat(newest).timestamp() - OVERLAP_S, UTC)
                rows = recent(params, cat, since.isoformat(timespec="seconds"))
            unique = {r["id"]: r for r in rows}
            known = {r[0] for r in db.execute("SELECT id FROM ads WHERE category = ?", (cat,))}
            new = sum(ad_id not in known for ad_id in unique)
            upsert(db, list(unique.values()), started)
            if full:
                gone = db.execute(
                    "UPDATE ads SET removed_at = ? WHERE category = ? AND last_seen < ? AND removed_at IS NULL",
                    (started, cat, started),
                ).rowcount
                on_dba = match_count(search_page(params, 1))
                print(f"{name}: {len(unique)} af {on_dba} på DBA, {new} nye, {gone} fjernet", file=sys.stderr)
            else:
                print(f"{name}: {new} nye", file=sys.stderr)
            db.commit()

        if not args.no_details:
            fetch_descriptions(db, pool)

    (total,) = db.execute("SELECT count(*) FROM ads WHERE removed_at IS NULL").fetchone()
    print(f"{total} aktive annoncer i {args.db}", file=sys.stderr)


if __name__ == "__main__":
    main()
