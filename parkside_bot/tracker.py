import logging
import sqlite3
from dataclasses import dataclass
from datetime import date

import requests

from . import campaigns as campaign_mod
from .db import tx
from .lidl import Product, fetch_catalog

log = logging.getLogger(__name__)


@dataclass
class Low:
    erp: str
    title: str
    url: str
    is_20v: bool
    brand: str
    price: float
    effective: float
    pct: float | None
    campaign_title: str | None
    campaign_end: str | None
    hist_min: float
    hist_since: str
    strict: bool
    model_min: float | None
    image: str | None = None


@dataclass
class RunResult:
    products: int
    lows: list[Low]
    new_campaigns: list[sqlite3.Row]
    unparsed_campaigns: list[sqlite3.Row]


def effective_price(price: float, pct: float | None) -> float:
    if not pct:
        return price
    return round(price * (1 - pct / 100), 2)


def store_campaigns(conn: sqlite3.Connection, found: list[campaign_mod.Campaign]) -> None:
    with tx(conn):
        for c in found:
            conn.execute(
                """INSERT INTO campaigns(id, url, title, pct, start, end, lidl_plus, source, terms)
                   VALUES(?,?,?,?,?,?,?, 'auto', ?)
                   ON CONFLICT(id) DO UPDATE SET url=excluded.url, title=excluded.title,
                     pct=COALESCE(excluded.pct, campaigns.pct),
                     start=COALESCE(excluded.start, campaigns.start),
                     end=COALESCE(excluded.end, campaigns.end),
                     lidl_plus=excluded.lidl_plus, terms=excluded.terms""",
                (
                    c.id,
                    c.url,
                    c.title,
                    c.pct,
                    c.start.isoformat() if c.start else None,
                    c.end.isoformat() if c.end else None,
                    int(c.lidl_plus),
                    c.terms,
                ),
            )
            if c.product_ids:
                conn.execute("DELETE FROM campaign_products WHERE campaign_id=?", (c.id,))
                conn.executemany(
                    "INSERT INTO campaign_products(campaign_id, product_id) VALUES(?, ?)",
                    [(c.id, pid) for pid in c.product_ids],
                )


def active_campaigns(conn: sqlite3.Connection, today: date) -> list[sqlite3.Row]:
    d = today.isoformat()
    return conn.execute(
        """SELECT * FROM campaigns
           WHERE pct IS NOT NULL AND end IS NOT NULL AND end >= ?
             AND (start IS NULL OR start <= ?)""",
        (d, d),
    ).fetchall()


def campaign_for(
    conn: sqlite3.Connection, title: str, product_id: int, active: list[sqlite3.Row]
) -> sqlite3.Row | None:
    best = None
    for c in active:
        if c["match_term"]:
            hit = c["match_term"].lower() in title.lower()
        else:
            hit = conn.execute(
                "SELECT 1 FROM campaign_products WHERE campaign_id=? AND product_id=?",
                (c["id"], product_id),
            ).fetchone() is not None
        if hit and (best is None or c["pct"] > best["pct"]):
            best = c
    return best


def record_prices(conn: sqlite3.Connection, products: list[Product], today: date) -> None:
    active = active_campaigns(conn, today)
    d = today.isoformat()
    with tx(conn):
        for p in products:
            c = campaign_for(conn, p.title, p.product_id, active)
            conn.execute(
                """INSERT INTO products(erp, product_id, title, brand, model_key, is_20v, url, image,
                                       first_seen, last_seen)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(erp) DO UPDATE SET title=excluded.title, brand=excluded.brand,
                     model_key=excluded.model_key, is_20v=excluded.is_20v, url=excluded.url,
                     image=COALESCE(excluded.image, products.image),
                     product_id=excluded.product_id, last_seen=excluded.last_seen""",
                (p.erp, p.product_id, p.title, p.brand, p.model_key, int(p.is_20v), p.url, p.image, d, d),
            )
            conn.execute(
                """INSERT INTO prices(erp, day, source, price, old_price, effective, campaign_id, available)
                   VALUES(?,?, 'live', ?,?,?,?,?)
                   ON CONFLICT(erp, day, source) DO UPDATE SET price=excluded.price,
                     old_price=excluded.old_price, effective=excluded.effective,
                     campaign_id=excluded.campaign_id, available=excluded.available""",
                (
                    p.erp,
                    d,
                    p.price,
                    p.old_price,
                    effective_price(p.price, c["pct"] if c else None),
                    c["id"] if c else None,
                    int(p.available),
                ),
            )


def recompute_today(conn: sqlite3.Connection, today: date) -> int:
    """Re-apply campaigns to today's prices, e.g. after a manual /coupon."""
    active = active_campaigns(conn, today)
    rows = conn.execute(
        """SELECT pr.erp, pr.price, po.title, po.product_id FROM prices pr
           JOIN products po ON po.erp = pr.erp WHERE pr.day=? AND pr.source='live'""",
        (today.isoformat(),),
    ).fetchall()
    changed = 0
    with tx(conn):
        for r in rows:
            c = campaign_for(conn, r["title"], r["product_id"], active)
            cur = conn.execute(
                """UPDATE prices SET effective=?, campaign_id=?
                   WHERE erp=? AND day=? AND source='live' AND (effective<>? OR campaign_id IS NOT ?)""",
                (
                    effective_price(r["price"], c["pct"] if c else None),
                    c["id"] if c else None,
                    r["erp"],
                    today.isoformat(),
                    effective_price(r["price"], c["pct"] if c else None),
                    c["id"] if c else None,
                ),
            )
            changed += cur.rowcount
    return changed


def find_lows(conn: sqlite3.Connection, today: date, min_history_days: int) -> list[Low]:
    """Articles whose effective price today is at or below everything seen before."""
    d = today.isoformat()
    rows = conn.execute(
        """SELECT pr.*, po.title, po.url, po.image, po.is_20v, po.brand, po.model_key,
                  c.title AS c_title, c.end AS c_end, c.pct AS c_pct
           FROM prices pr
           JOIN products po ON po.erp = pr.erp
           LEFT JOIN campaigns c ON c.id = pr.campaign_id
           WHERE pr.day = ? AND pr.source = 'live' AND pr.available = 1""",
        (d,),
    ).fetchall()
    lows = []
    for r in rows:
        hist = conn.execute(
            "SELECT MIN(effective) AS mn, MIN(day) AS since FROM prices WHERE erp=? AND day<?",
            (r["erp"], d),
        ).fetchone()
        if hist["mn"] is None:
            continue
        if (today - date.fromisoformat(hist["since"])).days < min_history_days:
            continue
        ref = conn.execute(
            "SELECT MIN(old_price) AS mn FROM prices WHERE erp=? AND old_price IS NOT NULL AND day<=?",
            (r["erp"], d),
        ).fetchone()["mn"]
        hist_min = min(v for v in (hist["mn"], ref) if v is not None)
        if r["effective"] > hist_min:
            continue
        model_min = conn.execute(
            """SELECT MIN(pr.effective) AS mn FROM prices pr JOIN products po ON po.erp = pr.erp
               WHERE po.model_key=? AND pr.erp<>? AND pr.day<=?""",
            (r["model_key"], r["erp"], d),
        ).fetchone()["mn"]
        lows.append(
            Low(
                erp=r["erp"],
                title=r["title"],
                url=r["url"],
                is_20v=bool(r["is_20v"]),
                brand=r["brand"],
                price=r["price"],
                effective=r["effective"],
                pct=r["c_pct"],
                campaign_title=r["c_title"],
                campaign_end=r["c_end"],
                hist_min=hist_min,
                hist_since=hist["since"],
                strict=r["effective"] < hist_min,
                model_min=model_min,
                image=r["image"],
            )
        )
    lows.sort(key=lambda lo: (not lo.strict, lo.effective / lo.price if lo.price else 1))
    return lows


def run(conn: sqlite3.Connection, session: requests.Session, today: date, min_history_days: int) -> RunResult:
    products = fetch_catalog(session)
    found = campaign_mod.detect(session)
    store_campaigns(conn, found)
    record_prices(conn, products, today)
    lows = find_lows(conn, today, min_history_days)

    new_campaigns = conn.execute(
        "SELECT * FROM campaigns WHERE notified=0 AND source='auto' AND pct IS NOT NULL AND end >= ?",
        (today.isoformat(),),
    ).fetchall()
    unparsed = conn.execute(
        "SELECT * FROM campaigns WHERE notified=0 AND source='auto' AND (pct IS NULL OR end IS NULL)"
    ).fetchall()
    log.info("run done: %d products, %d lows, %d new campaigns", len(products), len(lows), len(new_campaigns))
    return RunResult(len(products), lows, new_campaigns, unparsed)


def mark_campaigns_notified(conn: sqlite3.Connection, ids: list[str]) -> None:
    conn.executemany("UPDATE campaigns SET notified=1 WHERE id=?", [(i,) for i in ids])
