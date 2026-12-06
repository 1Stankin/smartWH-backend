"""Изменения остатков внутри транзакции подтверждения задания."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from addresses import normalize
from errors import ApiError

# Общий предел импорта, карты Qt и мобильных остатков.
MAX_INT = 2**31 - 1


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def cell_row(con: sqlite3.Connection, address: str) -> sqlite3.Row:
    address = normalize(address)
    if not address:
        raise ApiError(400, "missing_address", "Адрес ячейки не указан")
    row = con.execute("SELECT * FROM cells WHERE address = ?", (address,)).fetchone()
    if row is None:
        raise ApiError(404, "cell_not_found", f"Ячейка {address} не найдена")
    return row


def used_qty(con: sqlite3.Connection, cell_id: int) -> int:
    return con.execute(
        "SELECT COALESCE(SUM(qty), 0) AS total FROM stock WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()["total"]


def _position(con: sqlite3.Connection, cell_id: int, product_id: int) -> tuple[int, str | None]:
    row = con.execute(
        "SELECT qty, lot FROM stock WHERE cell_id = ? AND product_id = ?",
        (cell_id, product_id),
    ).fetchone()
    if row is None or not row["qty"]:
        return 0, None
    return row["qty"], row["lot"]


def apply_movement(con: sqlite3.Connection, task: sqlite3.Row, product_id: int, qty: int) -> None:
    """Сначала проверить обе ячейки, затем провести изменения с одной меткой времени."""
    stamp = now_iso()
    changes = []
    incoming_lot = None
    source_id = None
    if task["type"] in ("pick", "move"):
        source_id = cell_row(con, task["from_address"])["id"]
        available, incoming_lot = _position(con, source_id, product_id)
        if qty > available:
            raise ApiError(409, "insufficient_stock", f"Недостаточно остатка: доступно {available}")
        remaining = available - qty
        changes.append((source_id, product_id, remaining, incoming_lot if remaining else None, stamp))

    if task["type"] in ("place", "move"):
        target = cell_row(con, task["to_address"])
        if source_id == target["id"]:
            raise ApiError(400, "same_address", "Источник и цель перемещения совпадают")
        capacity = min(target["capacity"] or MAX_INT, MAX_INT)
        free = capacity - used_qty(con, target["id"])
        if qty > free:
            raise ApiError(
                409, "capacity_exceeded",
                f"Не хватает места в ячейке {target['address']}: свободно {max(free, 0)} единиц",
            )
        # Перемещение сохраняет общий остаток даже на полностью заполненном складе.
        if task["type"] == "place":
            total = con.execute("SELECT COALESCE(SUM(qty), 0) FROM stock").fetchone()[0]
            if total + qty > MAX_INT:
                raise ApiError(409, "capacity_exceeded", f"Общий остаток склада не может превышать {MAX_INT}")
        current, lot = _position(con, target["id"], product_id)
        # Одна строка на SKU. При смешении партий приписывать всему остатку одну из них нельзя.
        merged_lot = incoming_lot if not current or lot == incoming_lot else None
        changes.append((target["id"], product_id, current + qty, merged_lot, stamp))

    con.executemany(
        """INSERT INTO stock(cell_id, product_id, qty, lot, updated_at) VALUES(?, ?, ?, ?, ?)
           ON CONFLICT(cell_id, product_id) DO UPDATE SET
               qty = excluded.qty, lot = excluded.lot, updated_at = excluded.updated_at""",
        changes,
    )
