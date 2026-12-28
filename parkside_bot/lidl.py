import logging
import re
import time
from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

BASE = "https://www.lidl.de"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)
BRANDS = ("PARKSIDE", "PARKSIDE PERFORMANCE")
PAGE_SIZE = 60


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "de-DE,de;q=0.9"})
    retry = Retry(total=4, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


@dataclass
class Product:
    erp: str
    product_id: int
    title: str
    brand: str
    price: float
    old_price: float | None
    url: str
    available: bool
    image: str | None = None

    @property
    def model_key(self) -> str:
        return model_key(self.title)

    @property
    def is_20v(self) -> bool:
        return is_20v(self.title)


def model_key(title: str) -> str:
    """Generation-independent key, e.g. 'passk 20-li|mit akku und ladegerat'."""
    m = re.search(r"»([^«]+)«(.*)", title)
    if not m:
        return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    code = re.sub(r"\s+[A-Z]\d{1,2}$", "", m.group(1).strip())
    rest = m.group(2).lower()
    rest = re.sub(r"[^a-z0-9äöüß]+", " ", rest).strip()
    return f"{code.lower()}|{rest}"


def is_20v(title: str) -> bool:
    return bool(re.search(r"20\s?V\b|20-Li\b|\bPAPS? 20\d", title))


def _small_image(gd: dict) -> str | None:
    for img in gd.get("imageList_V2") or []:
        for variant in img.get("variants") or []:
            sizes = variant.get("sizes") or {}
            if sizes.get("smallUrl") or sizes.get("mediumUrl"):
                return sizes.get("smallUrl") or sizes.get("mediumUrl")
    return gd.get("image") or None


def _parse_item(item: dict) -> Product | None:
    gd = (item.get("gridbox") or {}).get("data") or {}
    price = gd.get("price") or {}
    if not gd.get("erpNumber") or price.get("price") is None:
        return None
    stock = gd.get("stockAvailability") or {}
    return Product(
        erp=str(gd["erpNumber"]),
        product_id=int(gd.get("productId") or gd["erpNumber"]),
        title=gd.get("fullTitle") or gd.get("title") or "",
        brand=(gd.get("brand") or {}).get("name", "") if isinstance(gd.get("brand"), dict) else "",
        price=float(price["price"]),
        old_price=float(price["oldPrice"]) if price.get("oldPrice") else None,
        url=BASE + (gd.get("canonicalUrl") or ""),
        available=bool(stock.get("onlineAvailable")),
        image=_small_image(gd),
    )


def fetch_brand(session: requests.Session, brand: str) -> list[Product]:
    products: list[Product] = []
    offset = 0
    while True:
        r = session.get(
            f"{BASE}/q/api/search",
            params={
                "q": "parkside",
                "brand": brand,
                "fetchsize": PAGE_SIZE,
                "offset": offset,
                "locale": "de_DE",
                "assortment": "DE",
                "version": "v2.0.0",
            },
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        items = data.get("items") or []
        for it in items:
            p = _parse_item(it)
            if p:
                p.brand = brand
                products.append(p)
        offset += PAGE_SIZE
        if not items or offset >= int(data.get("numFound") or 0):
            break
        time.sleep(0.5)
    return products


def fetch_catalog(session: requests.Session) -> list[Product]:
    seen: dict[str, Product] = {}
    for brand in BRANDS:
        for p in fetch_brand(session, brand):
            seen.setdefault(p.erp, p)
    log.info("catalog: %d products", len(seen))
    return list(seen.values())
