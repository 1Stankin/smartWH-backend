"""Схема БД, подключение и загрузка стартового набора склада."""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
from datetime import UTC, datetime

BASE = pathlib.Path(__file__).resolve().parent
DB_PATH = pathlib.Path(os.environ.get("WMS_DB") or BASE / "wms.db")
SEED_PATH = BASE / "seed.json"

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS cells (
    id       INTEGER PRIMARY KEY,
    address  TEXT NOT NULL UNIQUE,
    zone     TEXT NOT NULL,
    aisle    INTEGER NOT NULL DEFAULT 1,
    row      INTEGER NOT NULL,
    col      INTEGER NOT NULL,
    capacity INTEGER NOT NULL DEFAULT 0,
    kind     TEXT NOT NULL DEFAULT 'PICK_FACE'
);

CREATE TABLE IF NOT EXISTS products (
    id       INTEGER PRIMARY KEY,
    sku      TEXT NOT NULL UNIQUE,
    name     TEXT NOT NULL,
    barcode  TEXT NOT NULL UNIQUE,
    unit     TEXT NOT NULL DEFAULT 'шт.',
    category TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS stock (
    cell_id    INTEGER NOT NULL REFERENCES cells(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty        INTEGER NOT NULL CHECK (qty >= 0),
    lot        TEXT,
    updated_at TEXT,
    PRIMARY KEY (cell_id, product_id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    type         TEXT NOT NULL CHECK (type IN ('place', 'move', 'pick')),
    from_address TEXT,
    to_address   TEXT,
    product_id   INTEGER NOT NULL REFERENCES products(id),
    qty          INTEGER NOT NULL CHECK (qty > 0),
    status       TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'done', 'cancelled')),
    scanned_code TEXT,
    scanned_address TEXT,
    created_at   TEXT NOT NULL,
    done_at      TEXT,
    cancelled_at TEXT
);

CREATE TABLE IF NOT EXISTS log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER,
    type         TEXT NOT NULL,
    from_address TEXT,
    to_address   TEXT,
    sku          TEXT,
    product_name TEXT NOT NULL,
    unit         TEXT,
    qty          INTEGER NOT NULL,
    ts           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_log_task ON log(task_id);
CREATE INDEX IF NOT EXISTS idx_log_type ON log(type);
CREATE INDEX IF NOT EXISTS idx_log_ts ON log(ts);
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def reset() -> None:
    """Пересоздать базу с нуля. Вызывается только при старте."""
    for suffix in ("", "-wal", "-shm"):
        path = pathlib.Path(str(DB_PATH) + suffix)
        if path.exists():
            path.unlink()

    con = connect()
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        try:
            _fill(con, _bundled_seed())
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            con.commit()
        except Exception:
            con.rollback()
            raise
    finally:
        con.close()


def reset_data(dataset: dict | None = None) -> str:
    """Восстановить стартовый набор или атомарно заменить его новым."""
    imported_seed = None
    if dataset is not None:
        imported_seed = json.dumps(dataset, ensure_ascii=False, separators=(",", ":"))

    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        if dataset is not None:
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('imported_seed', ?)",
                (imported_seed,),
            )
        else:
            saved = con.execute("SELECT value FROM meta WHERE key = 'imported_seed'").fetchone()
            if saved is not None:
                dataset = json.loads(saved["value"])
            else:
                dataset = _bundled_seed()
                # У исходного демонабора сохраняем прежнюю нумерацию после сброса.
                con.execute("DELETE FROM sqlite_sequence WHERE name IN ('tasks', 'log')")

        con.execute("DELETE FROM log")
        con.execute("DELETE FROM tasks")
        con.execute("DELETE FROM stock")
        con.execute("DELETE FROM products")
        con.execute("DELETE FROM cells")
        token = _fill(con, dataset)
        con.commit()
        return token
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def ensure() -> None:
    """Создать базу или пересоздать, если схема устарела."""
    if not DB_PATH.exists():
        if not SEED_PATH.exists():
            raise RuntimeError("нет seed.json — запусти python import_dataset.py")
        reset()
        return

    con = connect()
    try:
        version = con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()

    if version != SCHEMA_VERSION:
        reset()


def _bundled_seed() -> dict:
    return json.loads(SEED_PATH.read_text(encoding="utf-8"))


def _fill(con: sqlite3.Connection, dataset: dict) -> str:
    """Залить seed и обновить метки внутри уже открытой транзакции."""
    _insert_seed(con, dataset)
    bump_version(con)
    token = datetime.now(UTC).isoformat(timespec="microseconds")
    con.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('reset_token', ?)", (token,)
    )
    return token


def reset_token(con: sqlite3.Connection) -> str:
    row = con.execute("SELECT value FROM meta WHERE key = 'reset_token'").fetchone()
    return row["value"] if row else ""


def state_version(con: sqlite3.Connection) -> int:
    """Растёт при каждом изменении склада: по нему считается ETag."""
    row = con.execute("SELECT value FROM meta WHERE key = 'state_version'").fetchone()
    return int(row["value"]) if row else 0


def bump_version(con: sqlite3.Connection) -> None:
    con.execute(
        """INSERT INTO meta(key, value) VALUES('state_version', '1')
           ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"""
    )


def _insert_seed(con: sqlite3.Connection, data: dict) -> None:
    """Вставка seed внутри уже открытой транзакции."""
    for cell in data["cells"]:
        con.execute(
            """INSERT INTO cells(address, zone, aisle, row, col, capacity, kind)
               VALUES(?, ?, ?, ?, ?, ?, ?)""",
            (
                cell["address"],
                cell["zone"],
                cell.get("aisle", 1),
                cell["row"],
                cell["col"],
                cell.get("capacity", 0),
                cell.get("kind", "PICK_FACE"),
            ),
        )
    for product in data["products"]:
        con.execute(
            """INSERT INTO products(sku, name, barcode, unit, category)
               VALUES(?, ?, ?, ?, ?)""",
            (
                product["sku"],
                product["name"],
                product["barcode"],
                product.get("unit", "шт."),
                product.get("category", ""),
            ),
        )
    for item in data["stock"]:
        cursor = con.execute(
            """INSERT INTO stock(cell_id, product_id, qty, lot, updated_at)
               SELECT c.id, p.id, ?, ?, ?
               FROM cells c, products p
               WHERE c.address = ? AND p.sku = ?""",
            (
                item["qty"],
                item.get("lot"),
                item.get("updated_at"),
                item["address"],
                item["sku"],
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"В остатках неизвестный адрес или SKU: {item['address']}, {item['sku']}")
