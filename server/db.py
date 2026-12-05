"""Схема БД, подключение и заполнение склада из seed.json."""
from __future__ import annotations

import json
import pathlib
import sqlite3

BASE = pathlib.Path(__file__).resolve().parent
DB_PATH = BASE / "wms.db"
SEED_PATH = BASE / "seed.json"

SCHEMA_VERSION = 3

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
    product_name TEXT NOT NULL,
    qty          INTEGER NOT NULL,
    ts           TEXT NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def reset() -> None:
    """Удалить базу и заново залить seed."""
    for suffix in ("", "-wal", "-shm"):
        path = pathlib.Path(str(DB_PATH) + suffix)
        if path.exists():
            path.unlink()

    con = connect()
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(SCHEMA)
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        _load_seed(con)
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


def _load_seed(con: sqlite3.Connection) -> None:
    data = json.loads(SEED_PATH.read_text(encoding="utf-8"))

    con.execute("BEGIN IMMEDIATE")
    try:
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
            con.execute(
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
        con.commit()
    except Exception:
        con.rollback()
        raise
