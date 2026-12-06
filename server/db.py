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

SCHEMA_VERSION = 9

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


# Выполняется после создания исходной схемы или при обновлении существующей БД v5.
ACCOUNT_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    login TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'employee'))
);
CREATE TABLE sessions (
    token_hash BLOB PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at INTEGER NOT NULL
);
CREATE TABLE employee_invitations (
    code_hash BLOB PRIMARY KEY NOT NULL,
    created_by INTEGER NOT NULL REFERENCES users(id),
    expires_at INTEGER NOT NULL
);
ALTER TABLE log ADD COLUMN employee_id INTEGER REFERENCES users(id);
"""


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
                con.execute("DELETE FROM sqlite_sequence WHERE name = 'log'")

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
    """Создать или обновить базу атомарно, сохранив данные склада."""
    con = connect()
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("BEGIN IMMEDIATE")
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        fresh = version == 0 and not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
        ).fetchone()
        if fresh:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)
            version = 5
        if version == 5:
            for statement in ACCOUNT_SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)
            version = 6
        if version == 6:
            # У выполненных до миграции заданий исходный план неизвестен.
            con.execute("ALTER TABLE tasks ADD COLUMN confirmed_plan_qty INTEGER CHECK (confirmed_plan_qty > 0)")
            version = 7
        if version == 7:
            con.execute("ALTER TABLE products ADD COLUMN source_name TEXT")
            if fresh:
                _fill(con, _bundled_seed())
            else:
                _restore_bundled_label_names(con)
            version = 8
        if version != 8:
            raise RuntimeError(f"Нет миграции для версии базы {version}")
        _upgrade_task_identity(con)
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.commit()
    finally:
        con.close()


def _upgrade_task_identity(con: sqlite3.Connection) -> None:
    # Числовой номер удобен в интерфейсе, но может повториться в новом файле БД.
    # ALTER сохраняет sqlite_sequence, включая номера ранее удалённых карточек.
    con.execute("ALTER TABLE tasks ADD COLUMN task_uid TEXT CHECK (length(task_uid) = 32)")
    con.execute("UPDATE tasks SET task_uid = lower(hex(randomblob(16)))")
    con.execute("CREATE UNIQUE INDEX idx_task_uid ON tasks(task_uid)")
    con.execute("""CREATE TRIGGER assign_task_uid AFTER INSERT ON tasks
                   WHEN NEW.task_uid IS NULL BEGIN
                     UPDATE tasks SET task_uid = lower(hex(randomblob(16))) WHERE id = NEW.id;
                   END""")
    con.execute("""CREATE TRIGGER protect_task_uid BEFORE UPDATE OF task_uid ON tasks
                   WHEN OLD.task_uid IS NOT NULL AND NEW.task_uid IS NOT OLD.task_uid BEGIN
                     SELECT RAISE(ABORT, 'task_uid is immutable');
                   END""")
    con.execute("CREATE INDEX idx_tasks_status_id ON tasks(status, id)")
    con.execute("CREATE INDEX idx_tasks_type_id ON tasks(type, id)")
    con.execute("ALTER TABLE log ADD COLUMN task_uid TEXT")
    con.execute("ALTER TABLE log ADD COLUMN planned_qty INTEGER")
    con.execute("ALTER TABLE log ADD COLUMN scanned_code TEXT")
    con.execute("ALTER TABLE log ADD COLUMN scanned_address TEXT")
    con.execute("""UPDATE log SET (task_uid, planned_qty, scanned_code, scanned_address) =
                   (SELECT t.task_uid, t.confirmed_plan_qty, t.scanned_code, t.scanned_address
                    FROM tasks AS t WHERE t.id = log.task_id AND t.status = 'done')""")
    # Некоторые ранние базы не имели ключа поколения.
    con.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('reset_token', ?)",
                (datetime.now(UTC).isoformat(timespec="microseconds"),))
    bump_version(con)


def _bundled_seed() -> dict:
    return json.loads(SEED_PATH.read_text(encoding="utf-8"))


def _restore_bundled_label_names(con: sqlite3.Connection) -> None:
    """В базе v7 и старых JSON исходные названия этикеток не сохранялись."""
    # Пользовательский набор самодостаточен даже без комплектного каталога.
    if not SEED_PATH.is_file():
        return
    labels = [
        (item["source_name"], item["sku"], item["barcode"], item["name"])
        for item in _bundled_seed()["products"]
        if item.get("source_name")
    ]
    con.executemany(
        """UPDATE products SET source_name = ?
           WHERE sku = ? AND barcode = ? AND name = ? AND source_name IS NULL""",
        labels,
    )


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
            """INSERT INTO products(sku, name, barcode, unit, category, source_name)
               VALUES(?, ?, ?, ?, ?, ?)""",
            (
                product["sku"],
                product["name"],
                product["barcode"],
                product.get("unit", "шт."),
                product.get("category", ""),
                product.get("source_name"),
            ),
        )
    _restore_bundled_label_names(con)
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
