"""One-off price history backfill from archive.org snapshots of lidl.de product pages.

Resumable: every finished article is remembered in the meta table.
Usage: python -m parkside_bot.backfill [--scope 20v|performance|all] [--limit N]
"""
import argparse
import json
import logging
import os
import re
import time

import requests

from .db import connect, get_meta, set_meta, tx
from .lidl import make_session

log = logging.getLogger(__name__)

CDX = "https://web.archive.org/cdx/search/cdx"
LD_JSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
DELAY = 1.5


def snapshot_price(body: str, erp: str) -> float | None:
    for raw in LD_JSON.findall(body):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "Product":
            continue
        if str(data.get("sku", "")) not in ("", erp) and not erp.startswith(str(data.get("sku", ""))):
            continue
        offers = data.get("offers") or []
        offers = offers if isinstance(offers, list) else [offers]
        prices = [float(o["price"]) for o in offers if isinstance(o, dict) and o.get("price") not in (None, "")]
        if prices:
            return min(prices)
    return None


def snapshots(session: requests.Session, url: str) -> list[str]:
    r = session.get(
        CDX,
        params={
            "url": url.replace("https://", ""),
            "output": "json",
            "filter": "statuscode:200",
            "collapse": "timestamp:8",
            "fl": "timestamp",
        },
        timeout=60,
    )
    r.raise_for_status()
    rows = r.json() if r.text.strip() else []
    return [row[0] for row in rows[1:]]


def backfill_product(session: requests.Session, conn, erp: str, url: str) -> int:
    added = 0
    for ts in snapshots(session, url):
        day = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        if conn.execute("SELECT 1 FROM prices WHERE erp=? AND day=? AND source='wayback'", (erp, day)).fetchone():
            continue
        time.sleep(DELAY)
        try:
            body = session.get(f"https://web.archive.org/web/{ts}id_/{url}", timeout=60).text
        except requests.RequestException as e:
            log.warning("snapshot %s %s: %s", erp, ts, e)
            continue
        price = snapshot_price(body, erp)
        if price is None:
            continue
        with tx(conn):
            conn.execute(
                """INSERT OR IGNORE INTO prices(erp, day, source, price, effective)
                   VALUES(?, ?, 'wayback', ?, ?)""",
                (erp, day, price, price),
            )
        added += 1
    return added


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--scope", choices=("20v", "performance", "all"), default="all")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    conn = connect(os.environ.get("DB_PATH", "/data/parkside.db"))
    session = make_session()
    where = {"20v": "is_20v=1", "performance": "brand='PARKSIDE PERFORMANCE'", "all": "1=1"}[args.scope]
    products = conn.execute(
        f"SELECT erp, url, title FROM products WHERE {where} "
        "ORDER BY is_20v DESC, brand='PARKSIDE PERFORMANCE' DESC, erp"
    ).fetchall()
    done = 0
    for p in products:
        if get_meta(conn, f"wayback:{p['erp']}"):
            continue
        try:
            n = backfill_product(session, conn, p["erp"], p["url"])
        except (requests.RequestException, ValueError) as e:
            log.warning("cdx %s failed: %s", p["erp"], e)
            time.sleep(30)
            continue
        set_meta(conn, f"wayback:{p['erp']}", str(n))
        log.info("%s: +%d  %s", p["erp"], n, p["title"][:70])
        done += 1
        if args.limit and done >= args.limit:
            break
        time.sleep(DELAY)


if __name__ == "__main__":
    main()
