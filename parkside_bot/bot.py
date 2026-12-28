import logging
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from html import escape

import requests

from . import tracker
from .config import Config
from .db import connect, get_meta, set_meta
from .format import campaign_block, eur, link, low_block, short_date
from .lidl import make_session
from .telegram import Telegram

log = logging.getLogger(__name__)

SCOPES = {"20v": "nur 20V-System", "performance": "nur PARKSIDE PERFORMANCE", "alle": "alle Parkside-Artikel"}
REALERT_DAYS = 30
MAX_ITEM_MESSAGES = 10
COMMANDS = [
    ("deals", "Aktuelle Rabatte (optional: Suchbegriff)"),
    ("tiefs", "Was ist heute auf Tiefstpreis?"),
    ("preis", "Preisverlauf: /preis PAPS 208"),
    ("aktionen", "Aktive Coupons und Aktionen"),
    ("coupon", "Coupon eintragen: /coupon 30 performance bis 02.01.2027"),
    ("watch", "Begriff immer melden: /watch kettensäge"),
    ("unwatch", "Begriff entfernen"),
    ("scope", "Benachrichtigungen: 20v | performance | alle"),
    ("check", "Jetzt sofort prüfen"),
    ("status", "Datenbestand"),
    ("help", "Hilfe"),
]
HELP = """<b>Parkside-Tiefstpreis-Bot</b>
Ich prüfe täglich alle Parkside- und Parkside-Performance-Artikel auf lidl.de, rechne aktive Coupons (z. B. Lidl Plus -30 %) ein und melde mich, wenn etwas so günstig ist wie noch nie.

/deals [begriff] – aktuelle Rabatte
/tiefs – alles, was heute auf Tiefstpreis ist
/preis &lt;begriff&gt; – Preisverlauf
/aktionen – erkannte Coupons/Aktionen
/coupon &lt;prozent&gt; &lt;begriff&gt; bis &lt;TT.MM.JJJJ&gt; – Coupon von Hand eintragen
/coupon_weg &lt;id&gt; – Coupon löschen
/watch &lt;begriff&gt; · /unwatch &lt;begriff&gt; · /watches
/scope 20v|performance|alle
/check – sofort prüfen
/status – Datenbestand"""


class Bot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.conn = connect(cfg.db_path)
        self.tg = Telegram(cfg.telegram_token)
        self.lock = threading.Lock()

    def today(self) -> date:
        return datetime.now(self.cfg.tz).date()

    # access control -------------------------------------------------------

    def is_allowed(self, chat_id: int) -> bool:
        if self.cfg.allowed_chat_ids:
            return chat_id in self.cfg.allowed_chat_ids
        return self.conn.execute("SELECT 1 FROM chats WHERE chat_id=?", (chat_id,)).fetchone() is not None

    def register(self, chat_id: int) -> bool:
        if self.cfg.allowed_chat_ids and chat_id not in self.cfg.allowed_chat_ids:
            return False
        if not self.cfg.allowed_chat_ids:
            known = self.conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            if known and not self.is_allowed(chat_id):
                return False
        self.conn.execute("INSERT OR IGNORE INTO chats(chat_id) VALUES(?)", (chat_id,))
        return True

    # scheduled run --------------------------------------------------------

    def run_check(self, reply_to: int | None = None) -> None:
        if not self.lock.acquire(blocking=False):
            if reply_to:
                self.tg.send(reply_to, "Läuft bereits, einen Moment.")
            return
        try:
            conn = connect(self.cfg.db_path)
            today = self.today()
            result = tracker.run(conn, make_session(), today, self.cfg.min_history_days)
            set_meta(conn, "last_run", datetime.now(self.cfg.tz).isoformat(timespec="minutes"))
            self.broadcast(conn, result, today, force_chat=reply_to)
            conn.close()
        except Exception as e:
            log.exception("check failed")
            for chat in self.chat_ids():
                self.tg.send(chat, f"⚠️ Prüflauf fehlgeschlagen: <code>{escape(str(e))[:500]}</code>")
        finally:
            self.lock.release()

    def chat_ids(self) -> list[int]:
        return [r["chat_id"] for r in self.conn.execute("SELECT chat_id FROM chats")]

    def matches(self, chat: sqlite3.Row, lo: tracker.Low, watches: list[str]) -> bool:
        if any(w.lower() in lo.title.lower() for w in watches):
            return True
        scope = chat["scope"]
        if scope == "20v":
            return lo.is_20v
        if scope == "performance":
            return lo.brand == "PARKSIDE PERFORMANCE"
        return True

    def broadcast(
        self, conn: sqlite3.Connection, result: tracker.RunResult, today: date, force_chat: int | None = None
    ) -> None:
        d = today.isoformat()
        realert_before = (today - timedelta(days=REALERT_DAYS)).isoformat()
        for chat in conn.execute("SELECT * FROM chats").fetchall():
            cid = chat["chat_id"]
            watches = [r["term"] for r in conn.execute("SELECT term FROM watches WHERE chat_id=?", (cid,))]
            notices: list[str] = []
            lows: list[tracker.Low] = []
            for c in result.new_campaigns:
                notices.append("Neue Aktion erkannt:\n" + campaign_block(self.campaign_row(c["id"], conn)))
            for c in result.unparsed_campaigns:
                notices.append(
                    "❓ Aktion gefunden, Rabatt/Zeitraum aber nicht automatisch lesbar:\n"
                    f'<a href="{escape(c["url"] or "", quote=True)}">{escape(c["title"])}</a>\n'
                    "Bitte mit /coupon eintragen."
                )
            for lo in result.lows:
                if not self.matches(chat, lo, watches):
                    continue
                prev = conn.execute(
                    "SELECT day FROM alerts WHERE chat_id=? AND erp=? AND effective=?",
                    (cid, lo.erp, lo.effective),
                ).fetchone()
                if prev and prev["day"] > realert_before and cid != force_chat:
                    continue
                conn.execute(
                    """INSERT INTO alerts(chat_id, erp, effective, day) VALUES(?,?,?,?)
                       ON CONFLICT(chat_id, erp, effective) DO UPDATE SET day=excluded.day""",
                    (cid, lo.erp, lo.effective, d),
                )
                lows.append(lo)
            if notices:
                self.tg.send(cid, "\n\n".join(notices))
            self.send_lows(cid, lows)
            if not notices and not lows and cid == force_chat:
                self.tg.send(cid, f"Geprüft: {result.products} Artikel, nichts Neues auf Tiefstpreis.")
        if not conn.execute("SELECT 1 FROM chats").fetchone():
            return
        tracker.mark_campaigns_notified(
            conn, [c["id"] for c in result.new_campaigns] + [c["id"] for c in result.unparsed_campaigns]
        )

    def send_lows(self, chat_id: int, lows: list[tracker.Low]) -> None:
        """One compact message per article so each can carry its own small product image."""
        for lo in lows[:MAX_ITEM_MESSAGES]:
            self.tg.send(chat_id, low_block(lo), image=lo.image)
        if len(lows) > MAX_ITEM_MESSAGES:
            rest = lows[MAX_ITEM_MESSAGES:]
            self.tg.send(
                chat_id,
                f"… und {len(rest)} weitere:\n" + "\n".join(f"• {link(lo.title, lo.url)} {eur(lo.effective)}" for lo in rest),
            )

    def campaign_row(self, cid: str, conn: sqlite3.Connection | None = None) -> sqlite3.Row:
        return (conn or self.conn).execute(
            """SELECT c.*, (SELECT COUNT(*) FROM campaign_products cp WHERE cp.campaign_id=c.id) AS items
               FROM campaigns c WHERE id=?""",
            (cid,),
        ).fetchone()

    def scheduler(self) -> None:
        conn = connect(self.cfg.db_path)
        while True:
            try:
                now = datetime.now(self.cfg.tz)
                for slot in self.cfg.run_times:
                    hh, mm = map(int, slot.split(":"))
                    key = f"slot_{slot}"
                    if (now.hour, now.minute) >= (hh, mm) and get_meta(conn, key) != now.date().isoformat():
                        log.info("scheduled run %s", slot)
                        self.run_check()
                        set_meta(conn, key, now.date().isoformat())
            except Exception:
                log.exception("scheduler error")
            time.sleep(30)

    # commands -------------------------------------------------------------

    def handle(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd[1:].split("@")[0].lower()
        arg = arg.strip()

        if cmd == "start":
            if self.register(chat_id):
                self.tg.send(chat_id, HELP + "\n\nDu bist angemeldet. Benachrichtigungen: " + SCOPES["20v"] + ".")
            else:
                self.tg.send(chat_id, "Dieser Bot ist privat.")
            return
        if not self.is_allowed(chat_id):
            self.tg.send(chat_id, "Dieser Bot ist privat.")
            return

        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            self.tg.send(chat_id, "Unbekannter Befehl. /help")
            return
        try:
            handler(chat_id, arg)
        except Exception as e:
            log.exception("command %s failed", cmd)
            self.tg.send(chat_id, f"Fehler: <code>{escape(str(e))[:300]}</code>")

    def cmd_help(self, chat_id: int, arg: str) -> None:
        self.tg.send(chat_id, HELP)

    def cmd_check(self, chat_id: int, arg: str) -> None:
        self.tg.send(chat_id, "Prüfe lidl.de …")
        threading.Thread(target=self.run_check, kwargs={"reply_to": chat_id}, daemon=True).start()

    def cmd_scope(self, chat_id: int, arg: str) -> None:
        arg = arg.lower()
        if arg not in SCOPES:
            cur = self.conn.execute("SELECT scope FROM chats WHERE chat_id=?", (chat_id,)).fetchone()["scope"]
            self.tg.send(chat_id, f"Aktuell: {SCOPES[cur]}.\nÄndern mit /scope 20v | performance | alle")
            return
        self.conn.execute("UPDATE chats SET scope=? WHERE chat_id=?", (arg, chat_id))
        self.tg.send(chat_id, f"Benachrichtigungen: {SCOPES[arg]}.")

    def cmd_watch(self, chat_id: int, arg: str) -> None:
        if not arg:
            self.cmd_watches(chat_id, arg)
            return
        self.conn.execute("INSERT OR IGNORE INTO watches(chat_id, term) VALUES(?, ?)", (chat_id, arg))
        self.tg.send(chat_id, f"Beobachte „{escape(arg)}“ (unabhängig von /scope).")

    def cmd_unwatch(self, chat_id: int, arg: str) -> None:
        n = self.conn.execute(
            "DELETE FROM watches WHERE chat_id=? AND lower(term)=lower(?)", (chat_id, arg)
        ).rowcount
        self.tg.send(chat_id, "Entfernt." if n else "Nicht gefunden. /watches")

    def cmd_watches(self, chat_id: int, arg: str) -> None:
        terms = [r["term"] for r in self.conn.execute("SELECT term FROM watches WHERE chat_id=?", (chat_id,))]
        self.tg.send(chat_id, "Beobachtet: " + (", ".join(escape(t) for t in terms) if terms else "nichts"))

    def latest_day(self) -> str | None:
        return self.conn.execute("SELECT MAX(day) FROM prices WHERE source='live'").fetchone()[0]

    def cmd_deals(self, chat_id: int, arg: str) -> None:
        day = self.latest_day()
        if not day:
            self.tg.send(chat_id, "Noch keine Daten. /check")
            return
        scope = self.conn.execute("SELECT scope FROM chats WHERE chat_id=?", (chat_id,)).fetchone()["scope"]
        where, params = ["pr.day=?", "pr.source='live'", "pr.available=1",
                         "(pr.effective < pr.price OR pr.old_price > pr.price)"], [day]
        if arg:
            where.append("lower(po.title) LIKE ?")
            params.append(f"%{arg.lower()}%")
        elif scope == "20v":
            where.append("po.is_20v=1")
        elif scope == "performance":
            where.append("po.brand='PARKSIDE PERFORMANCE'")
        rows = self.conn.execute(
            f"""SELECT pr.*, po.title, po.url, po.image, c.pct AS c_pct,
                       (SELECT MIN(p2.effective) FROM prices p2 WHERE p2.erp=pr.erp AND p2.day<pr.day) AS hist_min
                FROM prices pr JOIN products po ON po.erp=pr.erp
                LEFT JOIN campaigns c ON c.id=pr.campaign_id
                WHERE {' AND '.join(where)}
                ORDER BY pr.effective / COALESCE(pr.old_price, pr.price) ASC LIMIT 40""",
            params,
        ).fetchall()
        if not rows:
            self.tg.send(chat_id, "Keine reduzierten Artikel gefunden.")
            return
        def deal_line(r: sqlite3.Row) -> str:
            ref = r["old_price"] or r["price"]
            pct = round((1 - r["effective"] / ref) * 100)
            mark = " 🏆" if r["hist_min"] is not None and r["effective"] <= r["hist_min"] else ""
            extra = f" (inkl. {r['c_pct']:g} % Coupon)" if r["c_pct"] else ""
            return f"<b>{eur(r['effective'])}</b> statt {eur(ref)} −{pct} %{extra}{mark}"

        self.tg.send(chat_id, f"<b>Rabatte am {short_date(day)}</b>: {len(rows)} Artikel, die besten zuerst")
        for r in rows[:MAX_ITEM_MESSAGES]:
            self.tg.send(chat_id, f"{link(r['title'], r['url'])}\n{deal_line(r)}", image=r["image"])
        rest = rows[MAX_ITEM_MESSAGES:]
        if rest:
            self.tg.send(
                chat_id,
                f"… und {len(rest)} weitere:\n" + "\n".join(f"• {link(r['title'], r['url'])}\n  {deal_line(r)}" for r in rest),
            )

    def cmd_tiefs(self, chat_id: int, arg: str) -> None:
        day = self.latest_day()
        if not day:
            self.tg.send(chat_id, "Noch keine Daten. /check")
            return
        lows = tracker.find_lows(self.conn, date.fromisoformat(day), self.cfg.min_history_days)
        chat = self.conn.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
        watches = [r["term"] for r in self.conn.execute("SELECT term FROM watches WHERE chat_id=?", (chat_id,))]
        lows = [lo for lo in lows if arg.lower() in lo.title.lower()] if arg else [
            lo for lo in lows if self.matches(chat, lo, watches)
        ]
        if not lows:
            self.tg.send(chat_id, f"Nichts auf Tiefstpreis (mind. {self.cfg.min_history_days} Tage Daten nötig).")
            return
        self.send_lows(chat_id, lows)

    def cmd_preis(self, chat_id: int, arg: str) -> None:
        if not arg:
            self.tg.send(chat_id, "Beispiel: /preis PAPS 208")
            return
        products = self.conn.execute(
            "SELECT * FROM products WHERE lower(title) LIKE ? ORDER BY last_seen DESC, title LIMIT 6",
            (f"%{arg.lower()}%",),
        ).fetchall()
        if not products:
            self.tg.send(chat_id, "Nichts gefunden.")
            return
        blocks = []
        for p in products:
            hist = self.conn.execute(
                "SELECT day, price, effective, source FROM prices WHERE erp=? ORDER BY day", (p["erp"],)
            ).fetchall()
            if not hist:
                continue
            cur = hist[-1]
            mn = min(hist, key=lambda r: r["effective"])
            mx = max(hist, key=lambda r: r["price"])
            changes, last = [], None
            for r in hist:
                if r["effective"] != last:
                    changes.append(f"{short_date(r['day'])}: {eur(r['effective'])}")
                    last = r["effective"]
            blocks.append(
                f"{link(p['title'], p['url'])}\n"
                f"aktuell <b>{eur(cur['effective'])}</b>"
                + (f" (Listenpreis {eur(cur['price'])})" if cur["effective"] != cur["price"] else "")
                + f" · min {eur(mn['effective'])} ({short_date(mn['day'])}) · max {eur(mx['price'])}\n"
                f"Daten seit {short_date(hist[0]['day'])}, zuletzt gesehen {short_date(p['last_seen'])}\n"
                + "Verlauf: " + " → ".join(changes[-8:])
            )
        self.tg.send(chat_id, "\n\n".join(blocks) or "Keine Preisdaten.")

    def cmd_aktionen(self, chat_id: int, arg: str) -> None:
        today = self.today().isoformat()
        rows = self.conn.execute(
            "SELECT id FROM campaigns WHERE end IS NULL OR end >= ? ORDER BY end", (today,)
        ).fetchall()
        if not rows:
            self.tg.send(chat_id, "Keine aktiven Aktionen bekannt.")
            return
        self.tg.send(
            chat_id,
            "\n\n".join(f"<code>{escape(r['id'])}</code> " + campaign_block(self.campaign_row(r["id"])) for r in rows),
        )

    def cmd_coupon(self, chat_id: int, arg: str) -> None:
        m = re.match(r"(\d{1,2})\s*%?\s+(.+?)\s+bis\s+(\d{1,2}\.\d{1,2}\.\d{2,4})$", arg, re.I)
        if not m:
            self.tg.send(
                chat_id,
                "Format: /coupon &lt;prozent&gt; &lt;begriff im Titel&gt; bis &lt;TT.MM.JJJJ&gt;\n"
                "z. B. /coupon 30 performance bis 02.01.2027",
            )
            return
        pct, term, until = float(m.group(1)), m.group(2).strip(), m.group(3)
        fmt = "%d.%m.%Y" if len(until.split(".")[-1]) == 4 else "%d.%m.%y"
        end = datetime.strptime(until, fmt).date()
        cid = f"manual-{int(time.time())}"
        today = self.today()
        self.conn.execute(
            """INSERT INTO campaigns(id, title, pct, start, end, lidl_plus, match_term, source, notified)
               VALUES(?,?,?,?,?,0,?, 'manual', 1)""",
            (cid, f"{pct:g} % auf „{term}“", pct, today.isoformat(), end.isoformat(), term),
        )
        n = tracker.recompute_today(self.conn, today)
        self.tg.send(chat_id, f"Coupon <code>{cid}</code> gespeichert, {n} heutige Preise angepasst. /tiefs zeigt die Wirkung.")

    def cmd_coupon_weg(self, chat_id: int, arg: str) -> None:
        n = self.conn.execute("DELETE FROM campaigns WHERE id=?", (arg,)).rowcount
        self.conn.execute("DELETE FROM campaign_products WHERE campaign_id=?", (arg,))
        if n:
            tracker.recompute_today(self.conn, self.today())
        self.tg.send(chat_id, "Gelöscht." if n else "Unbekannte ID. /aktionen")

    def cmd_status(self, chat_id: int, arg: str) -> None:
        q = self.conn.execute
        products = q("SELECT COUNT(*) FROM products").fetchone()[0]
        live_days = q("SELECT COUNT(DISTINCT day) FROM prices WHERE source='live'").fetchone()[0]
        first = q("SELECT MIN(day) FROM prices").fetchone()[0]
        wayback = q("SELECT COUNT(*) FROM prices WHERE source='wayback'").fetchone()[0]
        self.tg.send(
            chat_id,
            f"Artikel: {products}\nEigene Messtage: {live_days}\nArchiv-Preispunkte: {wayback}\n"
            f"Daten seit: {short_date(first)}\nLetzter Lauf: {get_meta(self.conn, 'last_run') or '-'}\n"
            f"Läufe täglich um {', '.join(self.cfg.run_times)}",
        )

    # main loop ------------------------------------------------------------

    def poll(self) -> None:
        offset = None
        while True:
            try:
                for upd in self.tg.get_updates(offset):
                    offset = upd["update_id"] + 1
                    if "message" in upd:
                        self.handle(upd["message"])
            except (requests.RequestException, RuntimeError) as e:
                log.warning("polling: %s", e)
                time.sleep(5)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot = Bot(Config())
    try:
        bot.tg.set_commands(COMMANDS)
    except Exception as e:
        log.warning("setMyCommands failed: %s", e)
    threading.Thread(target=bot.scheduler, daemon=True).start()
    bot.poll()


if __name__ == "__main__":
    main()
