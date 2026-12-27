"""Detect cart-level discount campaigns (e.g. Lidl Plus -30% on PARKSIDE PERFORMANCE).

Such discounts are not part of the article price returned by the search API, they are
only deducted at checkout. Lidl advertises them via header marketing messages that link
to a campaign page listing the eligible articles; the terms (percentage, period) live in
a footnote that is served by /n/disclaimer-text/<id>.
"""
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime

import requests

from .lidl import BASE

log = logging.getLogger(__name__)

DISCOVERY_PAGES = (f"{BASE}/", f"{BASE}/c/parkside/s10068914")
CAMPAIGN_LINK = re.compile(r'href="((?:https://www\.lidl\.de)?/c/([a-z0-9-]+)/s(\d+))')
BANNER_LINK = re.compile(r'n-navigation__marketing-message--content"\s+href="([^"]+)"')
PRODUCT_LINK = re.compile(r'/p/[a-z0-9-]+/p(\d+)')
DISCLAIMER_IDS = re.compile(r'data-n-disclaimers="([^"]+)"')
PERCENT = re.compile(r"(\d{1,2})\s*%-?\s*(?:Rabatt|Nachlass|Preisvorteil)", re.I)
PERIOD = re.compile(r"vom\s+(\d{1,2}\.\d{1,2}\.\d{4})\s+bis\s+(?:zum\s+)?(\d{1,2}\.\d{1,2}\.\d{4})", re.I)
AT_CHECKOUT = re.compile(r"Bestellprozess|Warenkorb|an der Kasse|Coupon", re.I)
SLUG_HINT = re.compile(r"parkside|\d+-auf|prozent|rabatt|lidl-plus-aktion", re.I)
PAGE_STEP = 48


@dataclass
class Campaign:
    id: str
    url: str
    title: str
    pct: float | None
    start: date | None
    end: date | None
    lidl_plus: bool
    product_ids: set[int] = field(default_factory=set)
    terms: str = ""

    @property
    def parsed(self) -> bool:
        return self.pct is not None and self.end is not None


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _date(s: str) -> date:
    return datetime.strptime(s, "%d.%m.%Y").date()


def discover_urls(session: requests.Session) -> set[str]:
    urls: set[str] = set()
    for page in DISCOVERY_PAGES:
        try:
            body = session.get(page, timeout=30).text
        except requests.RequestException as e:
            log.warning("discovery %s failed: %s", page, e)
            continue
        for href in BANNER_LINK.findall(body):
            if "/c/" in href:
                urls.add(href if href.startswith("http") else BASE + href)
        for href, slug, _ in CAMPAIGN_LINK.findall(body):
            if SLUG_HINT.search(slug) and slug not in ("parkside", "lidl-plus"):
                urls.add(href if href.startswith("http") else BASE + href)
    return urls


def parse_terms(text: str) -> tuple[float | None, date | None, date | None, bool]:
    pct = PERCENT.search(text)
    period = PERIOD.search(text)
    return (
        float(pct.group(1)) if pct else None,
        _date(period.group(1)) if period else None,
        _date(period.group(2)) if period else None,
        "Lidl Plus" in text,
    )


def _page_id(url: str) -> str:
    m = re.search(r"/s(\d+)", url)
    return f"s{m.group(1)}" if m else url


def _collect_products(session: requests.Session, url: str, first_body: str) -> set[int]:
    ids = {int(x) for x in PRODUCT_LINK.findall(first_body)}
    offset = PAGE_STEP
    while offset < 2000:
        body = session.get(url, params={"offset": offset}, timeout=30).text
        new = {int(x) for x in PRODUCT_LINK.findall(body)} - ids
        if not new:
            break
        ids |= new
        offset += PAGE_STEP
    return ids


def inspect(session: requests.Session, url: str) -> Campaign | None:
    """Return a Campaign if the page announces a checkout discount on PARKSIDE articles."""
    body = session.get(url, timeout=30).text
    title_m = re.search(r"<title>(.*?)</title>", body, re.S)
    title = _text(title_m.group(1)) if title_m else url
    disclaimer_ids: list[str] = []
    for group in DISCLAIMER_IDS.findall(body):
        for d in group.split(","):
            d = d.strip()
            if d and d != "Basic" and d not in disclaimer_ids:
                disclaimer_ids.append(d)

    relevant: str | None = None
    for did in disclaimer_ids:
        try:
            r = session.get(f"{BASE}/n/disclaimer-text/{did}", params={"locale": "de-DE"}, timeout=30)
            text = _text(r.json().get("text", ""))
        except (requests.RequestException, ValueError):
            continue
        if re.search(r"parkside", text, re.I) and AT_CHECKOUT.search(text) and "%" in text:
            relevant = text
            break

    if relevant is None:
        if re.search(r"parkside", title, re.I) and "%" in title:
            relevant = ""
        else:
            return None

    pct, start, end, lidl_plus = parse_terms(relevant)
    return Campaign(
        id=_page_id(url),
        url=url,
        title=title,
        pct=pct,
        start=start,
        end=end,
        lidl_plus=lidl_plus,
        product_ids=_collect_products(session, url, body),
        terms=relevant,
    )


def detect(session: requests.Session) -> list[Campaign]:
    found = []
    for url in sorted(discover_urls(session)):
        try:
            c = inspect(session, url)
        except requests.RequestException as e:
            log.warning("campaign %s failed: %s", url, e)
            continue
        if c:
            log.info("campaign %s pct=%s %s-%s items=%d", c.id, c.pct, c.start, c.end, len(c.product_ids))
            found.append(c)
    return found
