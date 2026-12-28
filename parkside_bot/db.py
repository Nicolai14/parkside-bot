import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    erp TEXT PRIMARY KEY,
    product_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    brand TEXT NOT NULL,
    model_key TEXT NOT NULL,
    is_20v INTEGER NOT NULL,
    url TEXT NOT NULL,
    image TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS products_pid ON products(product_id);
CREATE INDEX IF NOT EXISTS products_model ON products(model_key);

-- source: 'live' (own crawl) or 'wayback' (archive.org backfill)
CREATE TABLE IF NOT EXISTS prices (
    erp TEXT NOT NULL,
    day TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live',
    price REAL NOT NULL,
    old_price REAL,
    effective REAL NOT NULL,
    campaign_id TEXT,
    available INTEGER,
    PRIMARY KEY (erp, day, source)
);
CREATE INDEX IF NOT EXISTS prices_day ON prices(day);

-- match: product ids in campaign_products, or (manual) a case-insensitive title term
CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    url TEXT,
    title TEXT NOT NULL,
    pct REAL,
    start TEXT,
    end TEXT,
    lidl_plus INTEGER NOT NULL DEFAULT 0,
    match_term TEXT,
    source TEXT NOT NULL,
    terms TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS campaign_products (
    campaign_id TEXT NOT NULL,
    product_id INTEGER NOT NULL,
    PRIMARY KEY (campaign_id, product_id)
);

CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT '20v',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS watches (
    chat_id INTEGER NOT NULL,
    term TEXT NOT NULL,
    PRIMARY KEY (chat_id, term)
);
CREATE TABLE IF NOT EXISTS alerts (
    chat_id INTEGER NOT NULL,
    erp TEXT NOT NULL,
    effective REAL NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (chat_id, erp, effective)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(products)")}
    if "image" not in columns:
        conn.execute("ALTER TABLE products ADD COLUMN image TEXT")


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
