"""WMS HIH 2026 — сервер: единое состояние склада для десктопа и телефона.

Принципы:
* сервер — единственный источник истины, клиенты только отображают;
* остаток хранится парой «ячейка + товар», адрес не может устареть;
* каждая операция идёт в транзакции: либо всё, либо ничего;
* повторное подтверждение не меняет остатки.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

import db
from addresses import normalize

app = FastAPI(
    title="WMS HIH 2026",
    version="1.0.0",
    description="Прототип WMS с адресным хранением: задания, остатки, журнал.",
)

# Ответы сжимаются: /state на 15 КБ по сети едет примерно втрое легче.
app.add_middleware(GZipMiddleware, minimum_size=800)

db.ensure()

TYPE_LABELS = {"place": "Размещение", "move": "Перемещение", "pick": "Отбор"}

TASK_SELECT = """
    SELECT t.id, t.type, t.from_address, t.to_address, t.qty, t.status,
           t.created_at, t.done_at, t.cancelled_at, t.scanned_code, t.scanned_address,
           p.sku, p.name AS product_name, p.barcode, p.unit
    FROM tasks t
    JOIN products p ON p.id = t.product_id
"""


# ---------------------------------------------------------------- ошибки


class ApiError(HTTPException):
    """HTTP-ошибка с машиночитаемым кодом: клиенту не нужно разбирать текст."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code=status_code, detail=message)
        self.code = code


@app.exception_handler(ApiError)
async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Некорректные данные запроса",
            "code": "validation_error",
            "errors": jsonable_encoder(exc.errors()),
        },
    )


# ---------------------------------------------------------------- модели


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["place", "move", "pick"]
    from_address: str | None = None
    to_address: str | None = None
    sku: str
    qty: int = Field(gt=0, le=100_000)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scanned_code: str | None = None
    scanned_address: str | None = None
    actual_qty: int | None = Field(default=None, gt=0, le=100_000)


class ScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scanned_code: str | None = None
    scanned_address: str | None = None


# ---------------------------------------------------------------- помощники


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def cell_row(con, address: str):
    address = normalize(address)
    if not address:
        raise ApiError(400, "missing_address", "Адрес ячейки не указан")
    row = con.execute("SELECT * FROM cells WHERE address = ?", (address,)).fetchone()
    if row is None:
        raise ApiError(404, "cell_not_found", f"Ячейка {address} не найдена")
    return row


def products_in_cell(con, cid: int) -> list[dict]:
    rows = con.execute(
        """SELECT p.sku, p.name, p.barcode, p.unit, p.category, s.qty, s.lot
           FROM stock s
           JOIN products p ON p.id = s.product_id
           WHERE s.cell_id = ? AND s.qty > 0
           ORDER BY p.name""",
        (cid,),
    ).fetchall()
    return [dict(r) for r in rows]


def cell_payload(con, address: str) -> dict:
    cell = cell_row(con, address)
    items = products_in_cell(con, cell["id"])
    total = sum(item["qty"] for item in items)
    capacity = cell["capacity"] or 0
    reserved = con.execute(
        """SELECT COALESCE(SUM(qty), 0) AS total FROM tasks
           WHERE status = 'new' AND to_address = ? AND type IN ('place', 'move')""",
        (cell["address"],),
    ).fetchone()["total"]
    return {
        "address": cell["address"],
        "zone": cell["zone"],
        "aisle": cell["aisle"],
        "row": cell["row"],
        "col": cell["col"],
        "capacity": capacity,
        "kind": cell["kind"],
        "total": total,
        "reserved": reserved,
        "free": max(capacity - total - reserved, 0) if capacity else None,
        "fill_percent": round(total / capacity * 100) if capacity else 0,
        "rows": items,
    }


def all_cell_payloads(con, with_rows: bool = True) -> list[dict]:
    """Один запрос вместо N+1: ячейки и их содержимое собираются разом.

    with_rows=False — облегчённый ответ для карты: только занятость,
    без списка товаров внутри каждой ячейки.
    """
    cells = con.execute(
        """SELECT id, address, zone, aisle, row, col, capacity, kind
           FROM cells ORDER BY zone, col"""
    ).fetchall()

    rows = con.execute(
        """SELECT s.cell_id, p.sku, p.name, p.barcode, p.unit, p.category, s.qty, s.lot
           FROM stock s
           JOIN products p ON p.id = s.product_id
           WHERE s.qty > 0
           ORDER BY p.name"""
    ).fetchall()

    by_cell: dict[int, list[dict]] = {}
    for row in rows:
        by_cell.setdefault(row["cell_id"], []).append(
            {
                "sku": row["sku"],
                "name": row["name"],
                "barcode": row["barcode"],
                "unit": row["unit"],
                "category": row["category"],
                "qty": row["qty"],
                "lot": row["lot"],
            }
        )

    reserved_by_address = {
        row["to_address"]: row["total"]
        for row in con.execute(
            """SELECT to_address, SUM(qty) AS total FROM tasks
               WHERE status = 'new' AND to_address IS NOT NULL
                 AND type IN ('place', 'move')
               GROUP BY to_address"""
        ).fetchall()
    }

    payloads = []
    for cell in cells:
        items = by_cell.get(cell["id"], [])
        total = sum(item["qty"] for item in items)
        capacity = cell["capacity"] or 0
        reserved = reserved_by_address.get(cell["address"], 0)
        payload = {
            "address": cell["address"],
            "zone": cell["zone"],
            "aisle": cell["aisle"],
            "row": cell["row"],
            "col": cell["col"],
            "capacity": capacity,
            "kind": cell["kind"],
            "total": total,
            "reserved": reserved,
            "free": max(capacity - total - reserved, 0) if capacity else None,
            "fill_percent": round(total / capacity * 100) if capacity else 0,
        }
        if with_rows:
            payload["rows"] = items
        else:
            payload["skus"] = len(items)
        payloads.append(payload)
    return payloads


def add_stock(con, address: str, product_id: int, delta: int) -> None:
    cell = cell_row(con, address)
    current = con.execute(
        "SELECT qty FROM stock WHERE cell_id = ? AND product_id = ?",
        (cell["id"], product_id),
    ).fetchone()
    available = current["qty"] if current else 0
    new_qty = available + delta

    if new_qty < 0:
        raise ApiError(
            409, "insufficient_stock", f"Недостаточно остатка: доступно {available}"
        )

    capacity = cell["capacity"] or 0
    if delta > 0 and capacity:
        others = con.execute(
            "SELECT COALESCE(SUM(qty), 0) AS total FROM stock "
            "WHERE cell_id = ? AND product_id <> ?",
            (cell["id"], product_id),
        ).fetchone()["total"]
        free = capacity - others - available
        if delta > free:
            raise ApiError(
                409,
                "capacity_exceeded",
                f"Не хватает места в ячейке {cell['address']}: свободно {max(free, 0)} единиц",
            )

    if current:
        con.execute(
            "UPDATE stock SET qty = ?, updated_at = ? WHERE cell_id = ? AND product_id = ?",
            (new_qty, now_iso(), cell["id"], product_id),
        )
    else:
        con.execute(
            """INSERT INTO stock(cell_id, product_id, qty, updated_at)
               VALUES(?, ?, ?, ?)""",
            (cell["id"], product_id, new_qty, now_iso()),
        )


def check_capacity(con, address: str, qty: int) -> None:
    """Хватит ли места с учётом уже лежащего товара и открытых заданий.

    Проверка на создании задания не даёт запланировать больше, чем влезет:
    два задания по 60 в ячейку на 100 отклоняются сразу, а не на подтверждении.
    """
    cell = cell_row(con, address)
    capacity = cell["capacity"] or 0
    if not capacity:
        return

    used = con.execute(
        "SELECT COALESCE(SUM(qty), 0) AS total FROM stock WHERE cell_id = ?",
        (cell["id"],),
    ).fetchone()["total"]
    pending = con.execute(
        """SELECT COALESCE(SUM(qty), 0) AS total FROM tasks
           WHERE status = 'new' AND to_address = ? AND type IN ('place', 'move')""",
        (cell["address"],),
    ).fetchone()["total"]

    free = capacity - used - pending
    if qty > free:
        raise ApiError(
            409,
            "capacity_exceeded",
            f"Не хватает места в ячейке {cell['address']}: вместимость {capacity}, "
            f"занято {used}, в открытых заданиях {pending}, свободно {max(free, 0)}",
        )


def task_payload(con, task_id: int) -> dict:
    row = con.execute(TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    if row is None:
        raise ApiError(404, "task_not_found", "Задание не найдено")
    data = dict(row)
    data["type_label"] = TYPE_LABELS[data["type"]]
    return data


# ---------------------------------------------------------------- служебное


@app.get("/")
def root():
    return {"service": "wms", "version": "1.0.0", "docs": "/docs", "state": "/state"}


@app.get("/health")
def health():
    return {"ok": True, "service": "wms"}


# ---------------------------------------------------------------- склад


@app.get("/state")
def state(request: Request, rows: bool = True):
    """Состояние склада.

    rows=false — только цифры по ячейкам, без товаров: заметно легче для карты.
    Если клиент присылает If-None-Match с прошлым ETag, а склад не менялся,
    сервер отвечает 304 без тела.
    """
    con = db.connect()
    try:
        token = db.reset_token(con)
        version = db.state_version(con)
        etag = f'W/"{token}-{version}"'

        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})

        return JSONResponse(
            {
                "reset_token": token,
                "version": version,
                "cells": all_cell_payloads(con, with_rows=rows),
            },
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )
    finally:
        con.close()


@app.get("/cells/{address}/stock")
def cell_stock(address: str):
    con = db.connect()
    try:
        return cell_payload(con, address)
    finally:
        con.close()


# ---------------------------------------------------------------- товары


@app.get("/products")
def products(
    q: str = Query(default="", max_length=100),
    in_stock: bool | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    con = db.connect()
    try:
        rows = con.execute(
            """SELECT p.sku, p.name, p.barcode, p.unit, p.category,
                      COALESCE(SUM(CASE WHEN s.qty > 0 THEN s.qty ELSE 0 END), 0) AS total
               FROM products p
               LEFT JOIN stock s ON s.product_id = p.id
               GROUP BY p.id
               ORDER BY p.name"""
        ).fetchall()
        items = [dict(row) for row in rows]

        needle = q.strip().lower()
        if needle:
            items = [
                item
                for item in items
                if needle in item["name"].lower()
                or needle in item["sku"].lower()
                or needle in item["barcode"]
            ]
        if in_stock:
            items = [item for item in items if item["total"] > 0]

        return {"count": len(items), "products": items[offset: offset + limit]}
    finally:
        con.close()


@app.get("/products/by-code/{code}")
def product_by_code(code: str):
    con = db.connect()
    try:
        row = con.execute(
            "SELECT id, sku, name, barcode, unit, category FROM products WHERE barcode = ?",
            (code.strip(),),
        ).fetchone()
        if row is None:
            raise ApiError(404, "unknown_code", f"Неизвестный код: {code}")
        return dict(row)
    finally:
        con.close()


@app.get("/products/{sku}/stock")
def product_stock(sku: str):
    con = db.connect()
    try:
        product = con.execute(
            "SELECT * FROM products WHERE sku = ?", (sku.strip(),)
        ).fetchone()
        if product is None:
            raise ApiError(404, "product_not_found", f"Товар {sku} не найден")

        rows = con.execute(
            """SELECT c.address, c.capacity, s.qty, s.lot, s.updated_at
               FROM stock s
               JOIN cells c ON c.id = s.cell_id
               WHERE s.product_id = ? AND s.qty > 0
               ORDER BY c.address""",
            (product["id"],),
        ).fetchall()

        locations = [dict(row) for row in rows]
        return {
            "sku": product["sku"],
            "name": product["name"],
            "barcode": product["barcode"],
            "unit": product["unit"],
            "category": product["category"],
            "total": sum(item["qty"] for item in locations),
            "locations": locations,
        }
    finally:
        con.close()


@app.get("/placement/suggest")
def placement_suggest(sku: str, qty: int = Query(default=1, ge=1, le=100_000)):
    sku = sku.strip()
    con = db.connect()
    try:
        product = con.execute(
            "SELECT id, sku, name FROM products WHERE sku = ?", (sku,)
        ).fetchone()
        if product is None:
            raise ApiError(404, "product_not_found", f"Товар {sku} не найден")

        cells = con.execute(
            """SELECT c.address, c.zone, c.kind, c.capacity,
                      COALESCE((SELECT SUM(s.qty) FROM stock s WHERE s.cell_id = c.id), 0) AS used,
                      COALESCE((SELECT SUM(t.qty) FROM tasks t
                                WHERE t.status = 'new' AND t.to_address = c.address
                                  AND t.type IN ('place', 'move')), 0) AS reserved,
                      COALESCE((SELECT SUM(s.qty) FROM stock s
                                WHERE s.cell_id = c.id AND s.product_id = ?), 0) AS same
               FROM cells c""",
            (product["id"],),
        ).fetchall()

        suggestions = []
        for cell in cells:
            free = (cell["capacity"] or 0) - cell["used"] - cell["reserved"]
            if free < qty:
                continue
            suggestions.append(
                {
                    "address": cell["address"],
                    "zone": cell["zone"],
                    "kind": cell["kind"],
                    "capacity": cell["capacity"],
                    "used": cell["used"],
                    "reserved": cell["reserved"],
                    "free": free,
                    "already_here": cell["same"],
                    "_score": (
                        0 if cell["same"] else 1,
                        0 if cell["kind"] == "PICK_FACE" else 1,
                        -free,
                    ),
                }
            )

        suggestions.sort(key=lambda item: item["_score"])
        for item in suggestions:
            item.pop("_score")

        return {
            "sku": product["sku"],
            "name": product["name"],
            "qty": qty,
            "suggestions": suggestions[:5],
        }
    finally:
        con.close()


# ---------------------------------------------------------------- задания


@app.post("/tasks", status_code=201)
def create_task(body: TaskIn):
    sku = body.sku.strip()
    from_address = normalize(body.from_address) if body.from_address else None
    to_address = normalize(body.to_address) if body.to_address else None

    if body.type == "place":
        if from_address:
            raise ApiError(
                400, "invalid_address", "Для размещения указывается только to_address"
            )
        if not to_address:
            raise ApiError(400, "missing_address", "Для размещения нужен to_address")
    elif body.type == "pick":
        if to_address:
            raise ApiError(
                400, "invalid_address", "Для отбора указывается только from_address"
            )
        if not from_address:
            raise ApiError(400, "missing_address", "Для отбора нужен from_address")
    else:
        if not from_address or not to_address:
            raise ApiError(
                400, "missing_address", "Для перемещения нужны from_address и to_address"
            )
        if from_address == to_address:
            raise ApiError(
                400, "same_address", "Источник и цель перемещения совпадают"
            )

    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        product = con.execute(
            "SELECT id, name FROM products WHERE sku = ?", (sku,)
        ).fetchone()
        if product is None:
            raise ApiError(404, "product_not_found", f"Товар {sku} не найден")

        for address in (from_address, to_address):
            if address:
                cell_row(con, address)

        if to_address and body.type in ("place", "move"):
            check_capacity(con, to_address, body.qty)

        cursor = con.execute(
            """INSERT INTO tasks(type, from_address, to_address, product_id, qty, created_at)
               VALUES(?, ?, ?, ?, ?, ?)""",
            (body.type, from_address, to_address, product["id"], body.qty, now_iso()),
        )
        task_id = cursor.lastrowid
        db.bump_version(con)
        con.commit()
        return task_payload(con, task_id)
    except ApiError:
        con.rollback()
        raise
    finally:
        con.close()


@app.get("/tasks")
def list_tasks(
    status: Literal["new", "done", "cancelled"] | None = None,
    type: Literal["place", "move", "pick"] | None = None,
):
    con = db.connect()
    try:
        query = TASK_SELECT
        conditions, params = [], []
        if status:
            conditions.append("t.status = ?")
            params.append(status)
        if type:
            conditions.append("t.type = ?")
            params.append(type)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY t.id DESC"

        rows = con.execute(query, tuple(params)).fetchall()
        tasks = []
        for row in rows:
            data = dict(row)
            data["type_label"] = TYPE_LABELS[data["type"]]
            tasks.append(data)
        return {"tasks": tasks}
    finally:
        con.close()


@app.get("/tasks/{task_id}")
def get_task(task_id: int):
    con = db.connect()
    try:
        return task_payload(con, task_id)
    finally:
        con.close()


@app.post("/tasks/{task_id}/scan")
def scan_task(task_id: int, body: ScanIn | None = None):
    """Проверка отсканированного кода и адреса без изменения остатков."""
    body = body or ScanIn()

    con = db.connect()
    try:
        task = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise ApiError(404, "task_not_found", "Задание не найдено")
        if task["status"] == "done":
            return {
                "ok": False,
                "code": "already_done",
                "message": "Задание уже выполнено",
                "task": task_id,
            }
        if task["status"] == "cancelled":
            raise ApiError(409, "task_cancelled", "Задание отменено")

        if not body.scanned_code and not body.scanned_address:
            raise ApiError(400, "scan_empty", "Нужен код товара или адрес ячейки")

        expected = [a for a in (task["from_address"], task["to_address"]) if a]

        product = con.execute(
            "SELECT * FROM products WHERE id = ?", (task["product_id"],)
        ).fetchone()

        scanned_address = None
        if body.scanned_address:
            scanned_address = normalize(body.scanned_address)
            if scanned_address not in expected:
                raise ApiError(
                    409,
                    "wrong_address",
                    f"Это другая ячейка: {scanned_address}. Ожидалась {', '.join(expected)}",
                )

        if body.scanned_code:
            scanned = con.execute(
                "SELECT * FROM products WHERE barcode = ?", (body.scanned_code.strip(),)
            ).fetchone()
            if scanned is None:
                raise ApiError(
                    409, "unknown_code", f"Неизвестный код: {body.scanned_code}"
                )
            if scanned["id"] != product["id"]:
                raise ApiError(
                    409, "wrong_product", f"Это другой товар: {scanned['name']}"
                )

        return {
            "ok": True,
            "task": task_id,
            "match": True,
            "product": {
                "sku": product["sku"],
                "name": product["name"],
                "barcode": product["barcode"],
                "unit": product["unit"],
                "category": product["category"],
            },
            "expected_addresses": expected,
            "scanned_address": scanned_address,
        }
    finally:
        con.close()


@app.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int):
    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        task = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise ApiError(404, "task_not_found", "Задание не найдено")
        if task["status"] == "done":
            raise ApiError(409, "already_done", "Задание уже выполнено")
        if task["status"] == "cancelled":
            con.rollback()
            return {"ok": True, "status": "cancelled", "task": task_id, "already": True}

        con.execute(
            "UPDATE tasks SET status='cancelled', cancelled_at=? WHERE id=?",
            (now_iso(), task_id),
        )
        db.bump_version(con)
        con.commit()
        return {"ok": True, "status": "cancelled", "task": task_id, "already": False}
    except ApiError:
        con.rollback()
        raise
    finally:
        con.close()


@app.delete("/tasks/{task_id}")
def delete_task(task_id: int):
    """Удалить задание из списка.

    Остатки не меняются: если задание было новым, освобождается только
    зарезервированное место. Журнал остаётся нетронутым — записи о
    выполненных операциях хранят свои данные и без задания.
    """
    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        task = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            con.rollback()
            return {
                "ok": True,
                "deleted": task_id,
                "already": True,
                "note": "Задание уже удалено, остатки не менялись",
            }

        con.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        db.bump_version(con)
        con.commit()
        return {
            "ok": True,
            "deleted": task_id,
            "status": task["status"],
            "already": False,
            "note": "Остатки не изменились, журнал сохранён",
        }
    except ApiError:
        con.rollback()
        raise
    finally:
        con.close()


@app.post("/tasks/{task_id}/confirm")
def confirm_task(task_id: int, body: ConfirmIn | None = None):
    body = body or ConfirmIn()
    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        task = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise ApiError(404, "task_not_found", "Задание не найдено")

        # идемпотентность: повтор не меняет остатки
        if task["status"] == "done":
            con.rollback()
            return {
                "ok": False,
                "code": "already_done",
                "message": "Задание уже выполнено",
                "task": task_id,
            }
        if task["status"] == "cancelled":
            raise ApiError(409, "task_cancelled", "Задание отменено")

        product = con.execute(
            "SELECT * FROM products WHERE id = ?", (task["product_id"],)
        ).fetchone()

        # подтверждение адреса: QR ячейки или ручной ввод
        expected = [a for a in (task["from_address"], task["to_address"]) if a]
        scanned_address = normalize(body.scanned_address) if body.scanned_address else None
        if scanned_address and scanned_address not in expected:
            raise ApiError(
                409,
                "wrong_address",
                f"Это другая ячейка: {scanned_address}. Ожидалась {', '.join(expected)}",
            )

        # сверка кода: обязательна для отбора, проверяется всегда, если передана
        scanned_code = body.scanned_code.strip() if body.scanned_code else None
        if scanned_code:
            scanned = con.execute(
                "SELECT * FROM products WHERE barcode = ?", (scanned_code,)
            ).fetchone()
            if scanned is None:
                raise ApiError(409, "unknown_code", f"Неизвестный код: {scanned_code}")
            if scanned["id"] != product["id"]:
                raise ApiError(
                    409, "wrong_product", f"Это другой товар: {scanned['name']}"
                )
        elif task["type"] == "pick":
            raise ApiError(400, "code_required", "Нужен отсканированный код товара")

        qty = body.actual_qty if body.actual_qty is not None else task["qty"]
        if qty > task["qty"]:
            raise ApiError(
                409,
                "quantity_exceeded",
                f"Фактическое количество больше плана: план {task['qty']}",
            )

        if task["type"] == "place":
            add_stock(con, task["to_address"], product["id"], qty)
        elif task["type"] == "pick":
            add_stock(con, task["from_address"], product["id"], -qty)
        else:
            add_stock(con, task["from_address"], product["id"], -qty)
            add_stock(con, task["to_address"], product["id"], qty)

        stamp = now_iso()
        con.execute(
            """UPDATE tasks SET status='done', scanned_code=?, scanned_address=?,
                                done_at=?, qty=? WHERE id=?""",
            (scanned_code, scanned_address, stamp, qty, task_id),
        )
        db.bump_version(con)
        con.execute(
            """INSERT INTO log(task_id, type, from_address, to_address,
                               sku, product_name, unit, qty, ts)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                task["type"],
                task["from_address"],
                task["to_address"],
                product["sku"],
                product["name"],
                product["unit"],
                qty,
                stamp,
            ),
        )
        con.commit()

        return {
            "ok": True,
            "task": task_id,
            "type": task["type"],
            "moved": qty,
            "product": product["name"],
            "cells": [cell_payload(con, address) for address in expected],
        }
    except ApiError:
        con.rollback()
        raise
    finally:
        con.close()


@app.get("/log")
def read_log(
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    task_id: int | None = None,
    type: Literal["place", "move", "pick"] | None = None,
    address: str | None = None,
    since: str | None = None,
    before: str | None = None,
):
    conditions: list[str] = []
    params: list = []

    if task_id is not None:
        conditions.append("task_id = ?")
        params.append(task_id)
    if type:
        conditions.append("type = ?")
        params.append(type)
    if address:
        normalized = normalize(address)
        conditions.append("(from_address = ? OR to_address = ?)")
        params.extend([normalized, normalized])
    for value, operator in ((since, ">="), (before, "<")):
        if value:
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                raise ApiError(400, "invalid_time", f"Некорректная дата: {value}")
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            conditions.append(f"ts {operator} ?")
            params.append(parsed.astimezone(UTC).isoformat(timespec="seconds"))

    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    con = db.connect()
    try:
        total = con.execute(
            "SELECT COUNT(*) AS n FROM log" + where, tuple(params)
        ).fetchone()["n"]
        rows = con.execute(
            "SELECT * FROM log" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        entries = []
        for row in rows:
            entry = dict(row)
            entry["type_label"] = TYPE_LABELS[entry["type"]]
            entries.append(entry)
        return {"count": total, "entries": entries}
    finally:
        con.close()


# ---------------------------------------------------------------- демо


@app.post("/reset")
def reset():
    db.reset_data()
    con = db.connect()
    try:
        return {
            "ok": True,
            "reset_token": db.reset_token(con),
            "message": "Склад сброшен к стартовым данным",
        }
    finally:
        con.close()
