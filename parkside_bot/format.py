from datetime import date
from html import escape

from .tracker import Low


def eur(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def short_date(iso: str | None) -> str:
    if not iso:
        return "?"
    d = date.fromisoformat(iso)
    return d.strftime("%d.%m.%Y")


def link(title: str, url: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(title)}</a>'


def coupon_note(pct: float | None, campaign_title: str | None, end: str | None) -> str:
    if not pct:
        return ""
    name = "Lidl Plus" if campaign_title and "plus" in campaign_title.lower() else "Aktion"
    until = f", bis {short_date(end)}" if end else ""
    return f" − {pct:g} % {name}{until}"


def low_block(lo: Low) -> str:
    head = "🏆 <b>Neues Allzeit-Tief</b>" if lo.strict else "🟰 <b>Tiefstpreis erreicht</b>"
    lines = [
        head,
        link(lo.title, lo.url),
        f"<b>{eur(lo.effective)}</b>"
        + (f" ({eur(lo.price)}{coupon_note(lo.pct, lo.campaign_title, lo.campaign_end)})" if lo.pct else ""),
        f"bisher min. {eur(lo.hist_min)} · Daten seit {short_date(lo.hist_since)}",
    ]
    if lo.model_min is not None and lo.model_min < lo.effective:
        lines.append(f"ℹ️ Anderes Generationsmodell gab es schon für {eur(lo.model_min)}")
    return "\n".join(lines)


def campaign_block(c) -> str:
    items = c["items"] if "items" in c.keys() else None
    parts = [f"🎟 <b>{escape(c['title'])}</b>"]
    if c["pct"] is not None:
        parts.append(f"{c['pct']:g} % Rabatt" + (" (nur Lidl Plus)" if c["lidl_plus"] else ""))
    if c["start"] or c["end"]:
        parts.append(f"{short_date(c['start']) if c['start'] else 'ab sofort'} bis {short_date(c['end'])}")
    if items is not None:
        parts.append(f"{items} Artikel")
    if c["match_term"]:
        parts.append(f"gilt für Titel mit „{escape(c['match_term'])}“")
    if c["url"]:
        parts.append(f'<a href="{escape(c["url"], quote=True)}">Aktionsseite</a>')
    return " · ".join(parts[:1]) + "\n" + " · ".join(parts[1:])
