import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _list(name: str) -> list[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


@dataclass(frozen=True)
class Config:
    telegram_token: str = field(default_factory=lambda: os.environ["TELEGRAM_TOKEN"])
    db_path: str = field(default_factory=lambda: os.environ.get("DB_PATH", "/data/parkside.db"))
    allowed_chat_ids: tuple[int, ...] = field(
        default_factory=lambda: tuple(int(v) for v in _list("ALLOWED_CHAT_IDS"))
    )
    run_times: tuple[str, ...] = field(
        default_factory=lambda: tuple(_list("RUN_TIMES") or ["07:30", "18:00"])
    )
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo(os.environ.get("TZ", "Europe/Berlin")))
    min_history_days: int = field(default_factory=lambda: int(os.environ.get("MIN_HISTORY_DAYS", "14")))
