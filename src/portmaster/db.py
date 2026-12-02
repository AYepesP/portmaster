"""SQLite snapshot schema and connections."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_summary (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    account_id INTEGER,
    currency TEXT NOT NULL,
    cash_available REAL NOT NULL DEFAULT 0,
    cash_in_pies REAL NOT NULL DEFAULT 0,
    cash_reserved REAL NOT NULL DEFAULT 0,
    invested_cost REAL NOT NULL DEFAULT 0,
    invested_value REAL NOT NULL DEFAULT 0,
    unrealized_pnl REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    total_value REAL NOT NULL DEFAULT 0,
    synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    ticker TEXT PRIMARY KEY,
    isin TEXT,
    name TEXT,
    currency TEXT,
    quantity REAL NOT NULL,
    quantity_available REAL,
    quantity_in_pies REAL,
    avg_price REAL,
    current_price REAL,
    total_cost REAL,
    current_value REAL,
    unrealized_pnl REAL,
    fx_impact REAL,
    wallet_currency TEXT,
    created_at TEXT,
    synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    side TEXT,
    status TEXT,
    ticker TEXT,
    isin TEXT,
    name TEXT,
    instrument_currency TEXT,
    order_currency TEXT,
    quantity REAL,
    filled_quantity REAL,
    filled_value REAL,
    created_at TEXT,
    fill_id INTEGER,
    fill_price REAL,
    fill_quantity REAL,
    filled_at TEXT,
    fill_type TEXT,
    trading_method TEXT,
    net_value REAL,
    realised_pnl REAL,
    fx_rate REAL,
    wallet_currency TEXT,
    initiated_from TEXT,
    raw_json TEXT,
    synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dividends (
    reference TEXT PRIMARY KEY,
    ticker TEXT,
    isin TEXT,
    name TEXT,
    type TEXT,
    amount REAL,
    amount_in_euro REAL,
    currency TEXT,
    ticker_currency TEXT,
    gross_amount_per_share REAL,
    quantity REAL,
    paid_on TEXT,
    raw_json TEXT,
    synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    reference TEXT PRIMARY KEY,
    type TEXT,
    amount REAL,
    currency TEXT,
    date_time TEXT,
    raw_json TEXT,
    synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    error TEXT,
    positions_count INTEGER DEFAULT 0,
    orders_upserted INTEGER DEFAULT 0,
    dividends_upserted INTEGER DEFAULT 0,
    transactions_upserted INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_orders_ticker ON orders(ticker);
CREATE INDEX IF NOT EXISTS idx_dividends_paid_on ON dividends(paid_on);
CREATE INDEX IF NOT EXISTS idx_dividends_ticker ON dividends(ticker);
CREATE INDEX IF NOT EXISTS idx_transactions_date_time ON transactions(date_time);
"""


def connect(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection. Read-only mode uses query_only + URI mode."""
    db_path = Path(db_path)
    if readonly:
        if not db_path.exists():
            raise FileNotFoundError(
                f"Database not found at {db_path}. Run `pm sync` first."
            )
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")

    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Apply schema and record version."""
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


@contextmanager
def rw_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path, readonly=False)
    try:
        init_db(conn)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def ro_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path, readonly=True)
    try:
        yield conn
    finally:
        conn.close()
