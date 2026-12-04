"""Схема БД, подключение и заполнение демо-склада."""
from __future__ import annotations

import json
import pathlib
import sqlite3

BASE = pathlib.Path(__file__).resolve().parent
DB_PATH = BASE / "wms.db"
SEED_PATH = BASE / "seed.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cells (
    id      INTEGER PRIMARY KEY,
    address TEXT NOT NULL UNIQUE,
    zone    TEXT NOT NULL,
    row     INTEGER NOT NULL,
    col     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id      INTEGER PRIMARY KEY,
    sku     TEXT NOT NULL UNIQUE,
    name    TEXT NOT NULL,
    barcode TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS stock (
    cell_id    INTEGER NOT NULL REFERENCES cells(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty        INTEGER NOT NULL CHECK (qty >= 0),
    PRIMARY KEY (cell_id, product_id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    type         TEXT NOT NULL CHECK (type IN ('place', 'move', 'pick')),
    from_address TEXT,
    to_address   TEXT,
    product_id   INTEGER NOT NULL REFERENCES products(id),
    qty          INTEGER NOT NULL CHECK (qty > 0),
    status       TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'done')),
    scanned_code TEXT,
    created_at   TEXT NOT NULL,
    done_at      TEXT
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
        _load_seed(con)
    finally:
        con.close()


def ensure() -> None:
    """Создать базу при первом запуске."""
    if DB_PATH.exists():
        return
    if not SEED_PATH.exists():
        raise RuntimeError("нет seed.json — запусти python build_seed.py")
    reset()


def _load_seed(con: sqlite3.Connection) -> None:
    data = json.loads(SEED_PATH.read_text(encoding="utf-8"))

    con.execute("BEGIN IMMEDIATE")
    try:
        for cell in data["cells"]:
            con.execute(
                "INSERT INTO cells(address, zone, row, col) VALUES(?, ?, ?, ?)",
                (cell["address"], cell["zone"], cell["row"], cell["col"]),
            )
        for product in data["products"]:
            con.execute(
                "INSERT INTO products(sku, name, barcode) VALUES(?, ?, ?)",
                (product["sku"], product["name"], product["barcode"]),
            )
        for item in data["stock"]:
            con.execute(
                """INSERT INTO stock(cell_id, product_id, qty)
                   SELECT c.id, p.id, ?
                   FROM cells c, products p
                   WHERE c.address = ? AND p.sku = ?""",
                (item["qty"], item["address"], item["sku"]),
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
