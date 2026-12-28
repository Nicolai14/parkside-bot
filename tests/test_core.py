import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from parkside_bot import tracker  # noqa: E402
from parkside_bot.backfill import snapshot_price  # noqa: E402
from parkside_bot.campaigns import parse_terms  # noqa: E402
from parkside_bot.db import connect  # noqa: E402
from parkside_bot.lidl import Product, _small_image, is_20v, model_key  # noqa: E402
from parkside_bot.telegram import Telegram, split  # noqa: E402

TERMS = (
    "60 30%-Rabatt auf ausgewählte PARKSIDE Performance Artikel: Angebot ausschließlich für Lidl Plus "
    "Nutzer. Der 30%-Rabatt gilt für ausgewählte PARKSIDE Performance Artikel bei einer Bestellung unter "
    "https://www.lidl.de/c/30-auf-parkside-performance/s10080471 vom 27.12.2026 bis 02.01.2027 "
    "(Aktionszeitraum). Der Rabatt wird automatisch im Bestellprozess abgezogen."
)


class ParsingTest(unittest.TestCase):
    def test_terms(self):
        pct, start, end, lidl_plus = parse_terms(TERMS)
        self.assertEqual(pct, 30.0)
        self.assertEqual(start, date(2026, 12, 27))
        self.assertEqual(end, date(2027, 1, 2))
        self.assertTrue(lidl_plus)

    def test_model_key_ignores_generation(self):
        a = model_key("PARKSIDE® 20 V Akku-Drehschlagschrauber »PASSK 20-Li C4«, ohne Akku und Ladegerät")
        b = model_key("PARKSIDE® 20 V Akku-Drehschlagschrauber »PASSK 20-Li B4«, ohne Akku und Ladegerät")
        c = model_key("PARKSIDE® 20 V Akku-Drehschlagschrauber »PASSK 20-Li C4«, mit Akku und Ladegerät")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_is_20v(self):
        self.assertTrue(is_20v("PARKSIDE PERFORMANCE® 20\xa0V Akku-Schlagbohrschrauber »PSBSAP 20-Li D4«"))
        self.assertTrue(is_20v("PARKSIDE® 20V Akku 4 Ah »PAP 204 A1«"))
        self.assertFalse(is_20v("PARKSIDE® 12 V Akku-Stichsäge »PSTKA 12 C3«"))
        self.assertFalse(is_20v("PARKSIDE PERFORMANCE® Herren Jeans Workwear"))

    def test_snapshot_price(self):
        body = (
            '<script type="application/ld+json">{"@context":"http://schema.org","@type":"Product",'
            '"sku":"100407757","offers":[{"@type":"Offer","price":19.99,"priceCurrency":"EUR"}]}</script>'
        )
        self.assertEqual(snapshot_price(body, "100407757"), 19.99)
        self.assertIsNone(snapshot_price(body, "999"))

    def test_get_updates_passes_timeouts(self):
        tg = Telegram("x")
        seen = {}

        def fake_call(method, http_timeout=30, **params):
            seen.update(method=method, http_timeout=http_timeout, **params)
            return []

        tg.call = fake_call
        tg.get_updates(5, timeout=50)
        self.assertEqual(seen["http_timeout"], 60)
        self.assertEqual(seen["timeout"], 50)
        self.assertEqual(seen["offset"], 5)

    def test_small_image_prefers_small_variant(self):
        gd = {
            "image": "https://x/big.jpg",
            "imageList_V2": [{"variants": [{"sizes": {"mediumUrl": "https://x/m.jpg", "smallUrl": "https://x/s.jpg"}}]}],
        }
        self.assertEqual(_small_image(gd), "https://x/s.jpg")
        self.assertEqual(_small_image({"image": "https://x/big.jpg"}), "https://x/big.jpg")
        self.assertIsNone(_small_image({}))

    def test_send_uses_small_preview_for_image(self):
        tg = Telegram("x")
        calls = []
        tg.call = lambda method, http_timeout=30, **params: calls.append(params)
        tg.send(1, "hallo", image="https://x/s.jpg")
        tg.send(1, "ohne bild")
        self.assertEqual(
            calls[0]["link_preview_options"],
            {"url": "https://x/s.jpg", "prefer_small_media": True, "show_above_text": False},
        )
        self.assertEqual(calls[1]["link_preview_options"], {"is_disabled": True})

    def test_split(self):
        text = "\n\n".join("x" * 1500 for _ in range(5))
        parts = split(text)
        self.assertTrue(all(len(p) <= 4000 for p in parts))
        self.assertEqual("".join(parts).count("x"), 7500)


def product(price, old=None, pid=1, title="PARKSIDE PERFORMANCE® 20 V Akku »PAPS 208 A1«"):
    return Product(
        erp=str(pid), product_id=pid, title=title, brand="PARKSIDE PERFORMANCE",
        price=price, old_price=old, url="https://www.lidl.de/p/x/p1", available=True,
    )


class LowDetectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.conn = connect(self.tmp.name)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def seed(self, day, price):
        tracker.record_prices(self.conn, [product(price)], date.fromisoformat(day))

    def test_migration_adds_image_column(self):
        import sqlite3
        path = self.tmp.name + ".old"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE products (erp TEXT PRIMARY KEY, product_id INTEGER NOT NULL, title TEXT NOT NULL, "
                    "brand TEXT NOT NULL, model_key TEXT NOT NULL, is_20v INTEGER NOT NULL, url TEXT NOT NULL, "
                    "first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)")
        old.commit()
        old.close()
        conn = connect(path)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(products)")}
        conn.close()
        os.unlink(path)
        self.assertIn("image", cols)

    def test_low_carries_image(self):
        p = product(59.99)
        p.image = "https://x/s.jpg"
        tracker.record_prices(self.conn, [p], date(2026, 8, 1))
        tracker.record_prices(self.conn, [p], date(2026, 12, 27))
        lows = tracker.find_lows(self.conn, date(2026, 12, 27), 14)
        self.assertEqual(lows[0].image, "https://x/s.jpg")

    def test_needs_history(self):
        self.seed("2026-12-20", 69.99)
        self.seed("2026-12-27", 49.99)
        self.assertEqual(tracker.find_lows(self.conn, date(2026, 12, 27), 14), [])

    def test_coupon_makes_new_low(self):
        self.seed("2026-08-01", 59.99)
        self.seed("2026-12-01", 69.99)
        self.conn.execute(
            "INSERT INTO campaigns(id, title, pct, start, end, lidl_plus, source) "
            "VALUES('s1', '30% auf Parkside Performance', 30, '2026-12-27', '2027-01-02', 1, 'auto')"
        )
        self.conn.execute("INSERT INTO campaign_products VALUES('s1', 1)")
        self.seed("2026-12-27", 69.99)
        lows = tracker.find_lows(self.conn, date(2026, 12, 27), 14)
        self.assertEqual(len(lows), 1)
        self.assertEqual(lows[0].effective, 48.99)
        self.assertTrue(lows[0].strict)
        self.assertEqual(lows[0].hist_min, 59.99)

    def test_tie_is_reported_not_strict(self):
        self.seed("2026-08-01", 49.99)
        self.seed("2026-12-27", 49.99)
        lows = tracker.find_lows(self.conn, date(2026, 12, 27), 14)
        self.assertEqual(len(lows), 1)
        self.assertFalse(lows[0].strict)

    def test_above_reference_price_is_no_low(self):
        self.seed("2026-08-01", 59.99)
        tracker.record_prices(self.conn, [product(54.99, old=49.99)], date(2026, 12, 27))
        self.assertEqual(tracker.find_lows(self.conn, date(2026, 12, 27), 14), [])

    def test_manual_coupon_recompute(self):
        self.seed("2026-08-01", 59.99)
        self.seed("2026-12-27", 69.99)
        self.conn.execute(
            "INSERT INTO campaigns(id, title, pct, start, end, match_term, source) "
            "VALUES('m1', 'x', 30, '2026-12-27', '2027-01-02', 'performance', 'manual')"
        )
        self.assertEqual(tracker.recompute_today(self.conn, date(2026, 12, 27)), 1)
        lows = tracker.find_lows(self.conn, date(2026, 12, 27), 14)
        self.assertEqual(lows[0].effective, 48.99)


if __name__ == "__main__":
    unittest.main()
