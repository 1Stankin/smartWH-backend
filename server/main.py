"""Smart Warehouse хранит общие данные склада для компьютера и телефона.

Принципы:
* сервер — единственный источник истины, клиенты только отображают;
* остаток хранится парой «ячейка + товар», адрес не может устареть;
* каждая операция идёт в транзакции: либо всё, либо ничего;
* повторное подтверждение не меняет остатки.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

import auth
import db
from errors import ApiError
from inventory import apply_movement, cell_row, now_iso, used_qty
from addresses import normalize
from dataset_upload import MAX_DATASET_BYTES, CsvDataset, DatasetSeed, parse_dataset

VERSION = "1.0.0"

app = FastAPI(
    title="Smart Warehouse API",
    version=VERSION,
    description="Управление складскими заданиями, остатками по ячейкам и журналом операций.",
)

# Ответы сжимаются: /state на 15 КБ по сети едет примерно втрое легче.
app.add_middleware(GZipMiddleware, minimum_size=800)

db.ensure()
app.include_router(auth.router)

TYPE_LABELS = {"place": "Размещение", "move": "Перемещение", "pick": "Отбор"}

TASK_SELECT = """
    SELECT t.id, t.task_uid, t.type, t.from_address, t.to_address, t.qty, t.status,
           CASE WHEN t.status = 'done' THEN t.confirmed_plan_qty ELSE t.qty END AS planned_qty,
           CASE WHEN t.status = 'done' THEN t.qty END AS actual_qty,
           t.created_at, t.done_at, t.cancelled_at, t.scanned_code, t.scanned_address,
           p.sku, p.name AS product_name, p.barcode, p.unit
    FROM tasks t
    JOIN products p ON p.id = t.product_id
"""


# ---------------------------------------------------------------- ошибки


@app.exception_handler(ApiError)
async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Pydantic включает исходные значения в errors(), в том числе пароли и коды.
    errors = exc.errors()
    if request.url.path.endswith(("/auth/register", "/auth/login")):
        errors = [{"loc": error["loc"], "type": error["type"]} for error in errors]
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Некорректные данные запроса",
            "code": "validation_error",
            "errors": jsonable_encoder(errors),
        },
    )


# ---------------------------------------------------------------- модели


TaskUid = Annotated[str | None, Header(alias="X-Task-Uid")]
WarehouseToken = Annotated[str | None, Header(alias="X-Warehouse-Token")]


class TaskRecord(BaseModel):
    id: int
    task_uid: str = Field(pattern=r"^[0-9a-f]{32}$")
    type: Literal["place", "move", "pick"]
    type_label: str
    status: Literal["new", "done", "cancelled"]
    sku: str
    product_name: str
    barcode: str
    unit: str
    from_address: str | None
    to_address: str | None
    qty: int
    planned_qty: int | None
    actual_qty: int | None
    scanned_code: str | None
    scanned_address: str | None
    created_at: str
    done_at: str | None
    cancelled_at: str | None


class TaskPage(BaseModel):
    tasks: list[TaskRecord]
    reset_token: str
    new_count: int
    has_more: bool
    next_before_id: int | None


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["place", "move", "pick"]
    from_address: str | None = None
    to_address: str | None = None
    sku: str
    qty: int = Field(strict=True, gt=0, le=100_000)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scanned_code: str | None = None
    scanned_address: str | None = None
    actual_qty: int | None = Field(default=None, strict=True, gt=0, le=100_000)


class ScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scanned_code: str | None = None
    scanned_address: str | None = None


class DatasetImportResult(BaseModel):
    ok: Literal[True]
    cells: int
    products: int
    stock_rows: int
    units: int
    reset_token: str


class DatasetImportError(BaseModel):
    code: str
    detail: str


# ---------------------------------------------------------------- помощники


def already_done(task_id: int) -> dict:
    return {
        "ok": False,
        "code": "already_done",
        "message": "Задание уже выполнено",
        "task": task_id,
    }


def check_identity(task, task_uid: str | None) -> None:
    if not task_uid:
        raise ApiError(428, "task_uid_required", "Обновите приложение и заново откройте задание")
    if task["task_uid"] != task_uid:
        raise ApiError(409, "stale_task", "Задание изменилось. Обновите очередь и откройте его заново")


def task_row(con, task_id: int, task_uid: str | None):
    row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise ApiError(404, "task_not_found", "Задание не найдено")
    check_identity(row, task_uid)
    return row


def product_row(con, product_id: int):
    row = con.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise ApiError(404, "product_not_found", "Товар задания не найден")
    return row


def stock_item(row) -> dict:
    return {
        "sku": row["sku"],
        "name": row["name"],
        "barcode": row["barcode"],
        "unit": row["unit"],
        "category": row["category"],
        "qty": row["qty"],
        "lot": row["lot"],
    }


def cell_view(cell, items: list[dict], reserved: int, with_rows: bool = True) -> dict:
    """Единый формат ячейки для /state, /cells и ответа на подтверждение."""
    total = sum(item["qty"] for item in items)
    capacity = cell["capacity"] or 0
    view = {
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
        view["rows"] = items
    else:
        view["skus"] = len(items)
    return view


def products_in_cell(con, cell_id: int) -> list[dict]:
    rows = con.execute(
        """SELECT p.sku, p.name, p.barcode, p.unit, p.category, s.qty, s.lot
           FROM stock s
           JOIN products p ON p.id = s.product_id
           WHERE s.cell_id = ? AND s.qty > 0
           ORDER BY p.name""",
        (cell_id,),
    ).fetchall()
    return [stock_item(row) for row in rows]


def reserved_qty(con, address: str) -> int:
    """Сколько единиц ещё приедет в ячейку по открытым заданиям."""
    return con.execute(
        """SELECT COALESCE(SUM(qty), 0) AS total FROM tasks
           WHERE status = 'new' AND to_address = ? AND type IN ('place', 'move')""",
        (address,),
    ).fetchone()["total"]


def reserved_by_address(con) -> dict[str, int]:
    rows = con.execute(
        """SELECT to_address, SUM(qty) AS total FROM tasks
           WHERE status = 'new' AND to_address IS NOT NULL
             AND type IN ('place', 'move')
           GROUP BY to_address"""
    ).fetchall()
    return {row["to_address"]: row["total"] for row in rows}


def cell_payload(con, address: str) -> dict:
    cell = cell_row(con, address)
    items = products_in_cell(con, cell["id"])
    return cell_view(cell, items, reserved_qty(con, cell["address"]))


def all_cell_payloads(con, with_rows: bool = True) -> list[dict]:
    """Все ячейки тремя запросами вместо запроса на каждую.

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
        by_cell.setdefault(row["cell_id"], []).append(stock_item(row))

    reserved = reserved_by_address(con)
    return [
        cell_view(
            cell,
            by_cell.get(cell["id"], []),
            reserved.get(cell["address"], 0),
            with_rows,
        )
        for cell in cells
    ]


def check_capacity(con, address: str, qty: int) -> None:
    """Хватит ли места с учётом уже лежащего товара и открытых заданий.

    Проверка на создании задания не даёт запланировать больше, чем влезет:
    два задания по 60 в ячейку на 100 отклоняются сразу, а не на подтверждении.
    """
    cell = cell_row(con, address)
    capacity = cell["capacity"] or 0
    if not capacity:
        return

    used = used_qty(con, cell["id"])
    pending = reserved_qty(con, cell["address"])
    free = capacity - used - pending
    if qty > free:
        raise ApiError(
            409,
            "capacity_exceeded",
            f"Не хватает места в ячейке {cell['address']}: вместимость {capacity}, "
            f"занято {used}, в открытых заданиях {pending}, свободно {max(free, 0)}",
        )


def check_scanned_address(scanned: str | None, expected: list[str]) -> str | None:
    """Отсканированная ячейка должна быть одной из адресов задания."""
    if not scanned:
        return None
    address = normalize(scanned)
    if address not in expected:
        raise ApiError(
            409,
            "wrong_address",
            f"Это другая ячейка: {address}. Ожидалась {', '.join(expected)}",
        )
    return address


def check_scanned_code(con, raw_code: str | None, product) -> str | None:
    """Проверка штрихкода товара. Возвращает код в нормальном виде."""
    if not raw_code:
        return None
    code = raw_code.strip()
    scanned = con.execute(
        "SELECT * FROM products WHERE barcode = ?", (code,)
    ).fetchone()
    if scanned is None:
        raise ApiError(409, "unknown_code", f"Неизвестный код: {raw_code}")
    if scanned["id"] != product["id"]:
        raise ApiError(409, "wrong_product", f"Это другой товар: {scanned['name']}")
    return code


def task_dict(row) -> dict:
    data = dict(row)
    data["type_label"] = TYPE_LABELS[data["type"]]
    return data


def task_payload(con, task_id: int) -> dict:
    row = con.execute(TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    if row is None:
        raise ApiError(404, "task_not_found", "Задание не найдено")
    return task_dict(row)


# ---------------------------------------------------------------- служебное


@app.get("/")
def root():
    return {"service": "wms", "version": VERSION, "docs": "/docs", "state": "/state"}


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
        con.execute("BEGIN")
        token = db.reset_token(con)
        version = db.state_version(con)
        etag = f'W/"state-{token}-{version}-{int(rows)}"'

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
        con.execute("BEGIN")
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
        con.execute("BEGIN")
        token = db.reset_token(con)
        rows = con.execute(
            """SELECT p.sku, p.name, p.source_name, p.barcode, p.unit, p.category,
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
                or needle in (item["source_name"] or "").lower()
                or needle in item["sku"].lower()
                or needle in item["barcode"]
            ]
        if in_stock:
            items = [item for item in items if item["total"] > 0]

        return {"reset_token": token, "count": len(items), "products": items[offset: offset + limit]}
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
        con.execute("BEGIN")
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
        con.execute("BEGIN")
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


@app.post("/tasks", status_code=201, response_model=TaskRecord, dependencies=[Depends(auth.warehouse_admin)])
def create_task(body: TaskIn, warehouse_token: WarehouseToken = None):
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
        if warehouse_token is not None and warehouse_token != db.reset_token(con):
            raise ApiError(409, "stale_warehouse", "Склад изменился. Обновите данные и создайте задание заново")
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
        task = task_payload(con, task_id)
        con.commit()
        return task
    except ApiError:
        con.rollback()
        raise
    finally:
        con.close()


@app.get("/tasks", response_model=TaskPage)
def list_tasks(
    status: Literal["new", "done", "cancelled"] | None = None,
    type: Literal["place", "move", "pick"] | None = None,
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    before_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    if_none_match: Annotated[str | None, Header()] = None,
    response: Response = None,
):
    con = db.connect()
    try:
        con.execute("BEGIN")
        token = db.reset_token(con)
        version = db.state_version(con)
        etag = f'W/"tasks-{token}-{version}-{status}-{type}-{limit}-{before_id}"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if if_none_match == etag:
            return Response(status_code=304, headers=headers)
        if response is not None:
            response.headers.update(headers)
        query = TASK_SELECT
        conditions, params = [], []
        if status:
            conditions.append("t.status = ?")
            params.append(status)
        if type:
            conditions.append("t.type = ?")
            params.append(type)
        if before_id is not None:
            conditions.append("t.id < ?")
            params.append(before_id)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY t.id DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit + 1)

        rows = con.execute(query, tuple(params)).fetchall()
        more = limit is not None and len(rows) > limit
        if more:
            rows.pop()
        count = con.execute("SELECT COUNT(*) FROM tasks WHERE status='new'").fetchone()[0]
        return {
            "tasks": [task_dict(row) for row in rows],
            "reset_token": token, "new_count": count,
            "has_more": more, "next_before_id": rows[-1]["id"] if more else None,
        }
    finally:
        con.close()


@app.get("/tasks/{task_id}", response_model=TaskRecord)
def get_task(task_id: int):
    con = db.connect()
    try:
        return task_payload(con, task_id)
    finally:
        con.close()


@app.post("/tasks/{task_id}/scan")
def scan_task(task_id: int, body: ScanIn | None = None, task_uid: TaskUid = None):
    """Проверка отсканированного кода и адреса без изменения остатков."""
    body = body or ScanIn()

    con = db.connect()
    try:
        con.execute("BEGIN")
        task = task_row(con, task_id, task_uid)
        if task["status"] == "done":
            return already_done(task_id)
        if task["status"] == "cancelled":
            raise ApiError(409, "task_cancelled", "Задание отменено")

        if not body.scanned_code and not body.scanned_address:
            raise ApiError(400, "scan_empty", "Нужен код товара или адрес ячейки")

        expected = [a for a in (task["from_address"], task["to_address"]) if a]
        product = product_row(con, task["product_id"])
        scanned_address = check_scanned_address(body.scanned_address, expected)
        check_scanned_code(con, body.scanned_code, product)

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


@app.post("/tasks/{task_id}/cancel", dependencies=[Depends(auth.warehouse_admin)])
def cancel_task(task_id: int, task_uid: TaskUid = None):
    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        task = task_row(con, task_id, task_uid)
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


@app.delete("/tasks/{task_id}", dependencies=[Depends(auth.warehouse_admin)])
def delete_task(task_id: int, task_uid: TaskUid = None):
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

        check_identity(task, task_uid)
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
    finally:
        con.close()


@app.post("/tasks/{task_id}/confirm")
def confirm_task(
    task_id: int, body: ConfirmIn | None = None,
    user=Depends(auth.session_user), task_uid: TaskUid = None,
):
    body = body or ConfirmIn()
    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        task = task_row(con, task_id, task_uid)

        # идемпотентность: повтор не меняет остатки
        if task["status"] == "done":
            con.rollback()
            return already_done(task_id)
        if task["status"] == "cancelled":
            raise ApiError(409, "task_cancelled", "Задание отменено")

        product = product_row(con, task["product_id"])

        # подтверждение адреса: QR ячейки или ручной ввод
        expected = [a for a in (task["from_address"], task["to_address"]) if a]
        scanned_address = check_scanned_address(body.scanned_address, expected)

        # сверка кода: обязательна для отбора, проверяется всегда, если передана
        scanned_code = check_scanned_code(con, body.scanned_code, product)
        if not scanned_code and task["type"] == "pick":
            raise ApiError(400, "code_required", "Нужен отсканированный код товара")

        qty = body.actual_qty if body.actual_qty is not None else task["qty"]
        if qty > task["qty"]:
            raise ApiError(
                409,
                "quantity_exceeded",
                f"Фактическое количество больше плана: план {task['qty']}",
            )

        apply_movement(con, task, product["id"], qty)

        stamp = now_iso()
        con.execute(
            """UPDATE tasks SET status='done', scanned_code=?, scanned_address=?,
                                done_at=?, confirmed_plan_qty=qty, qty=? WHERE id=?""",
            (scanned_code, scanned_address, stamp, qty, task_id),
        )
        db.bump_version(con)
        con.execute(
            """INSERT INTO log(task_id, type, from_address, to_address,
                               sku, product_name, unit, qty, ts, employee_id,
                               task_uid, planned_qty, scanned_code, scanned_address)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                user["id"] if user else None,
                task["task_uid"], task["qty"], scanned_code, scanned_address,
            ),
        )
        cells = [cell_payload(con, address) for address in expected]
        con.commit()

        return {
            "ok": True,
            "task": task_id,
            "type": task["type"],
            "moved": qty,
            "product": product["name"],
            "cells": cells,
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
    user=Depends(auth.session_user),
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
        con.execute("BEGIN")
        total = con.execute(
            "SELECT COUNT(*) AS n FROM log" + where, tuple(params)
        ).fetchone()["n"]
        rows = con.execute(
            """SELECT log.*, users.name AS employee_name FROM log
               LEFT JOIN users ON users.id = log.employee_id"""
            + where + " ORDER BY log.id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        entries = []
        for row in rows:
            entry = dict(row)
            if user is None or user["role"] != "admin":
                entry.pop("scanned_code", None)
                entry.pop("scanned_address", None)
            if user is None:
                entry["employee_id"] = None
                entry["employee_name"] = None
            entry["type_label"] = TYPE_LABELS[entry["type"]]
            entries.append(entry)
        return {"count": total, "entries": entries}
    finally:
        con.close()


# ---------------------------------------------------------------- стартовый набор


@app.get("/dataset/export", response_model=DatasetSeed)
def export_dataset():
    """Выгрузить каталог, ячейки и текущие остатки из одного снимка склада."""
    con = db.connect()
    try:
        con.execute("BEGIN")
        cells = con.execute(
            "SELECT address, zone, aisle, row, col, capacity, kind FROM cells ORDER BY id"
        )
        dataset = {"cells": [dict(row) for row in cells]}
        products = con.execute(
            "SELECT sku, name, source_name, barcode, unit, category FROM products ORDER BY id"
        )
        dataset["products"] = [dict(row) for row in products]
        stock = con.execute(
            """SELECT c.address, p.sku, s.qty, s.lot, s.updated_at
               FROM stock s JOIN cells c ON c.id = s.cell_id
               JOIN products p ON p.id = s.product_id
               ORDER BY s.cell_id, s.product_id"""
        )
        dataset["stock"] = [dict(row) for row in stock]
    finally:
        con.close()

    return JSONResponse(dataset, headers={
        "Cache-Control": "no-store",
        "Content-Disposition": 'attachment; filename="warehouse-dataset.json"',
    })


def _import_dataset(payload: bytes, media_type: str) -> DatasetImportResult:
    try:
        dataset = parse_dataset(payload, media_type)
    except ValueError as exc:
        raise ApiError(422, "invalid_dataset", str(exc)) from exc

    return DatasetImportResult(
        ok=True,
        cells=len(dataset["cells"]),
        products=len(dataset["products"]),
        stock_rows=len(dataset["stock"]),
        units=sum(row["qty"] for row in dataset["stock"]),
        reset_token=db.reset_data(dataset),
    )


@app.post(
    "/dataset/import",
    dependencies=[Depends(auth.warehouse_admin)],
    response_model=DatasetImportResult,
    responses={
        413: {"model": DatasetImportError, "description": "dataset_too_large"},
        415: {"model": DatasetImportError, "description": "unsupported_format"},
        422: {"model": DatasetImportError, "description": "invalid_dataset"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": TypeAdapter(DatasetSeed | CsvDataset).json_schema(
                        ref_template="#/paths/~1dataset~1import/post/requestBody/content/application~1json/schema/$defs/{model}"
                    )
                },
                "application/zip": {"schema": {"type": "string", "format": "binary"}},
            },
        }
    },
)
async def import_dataset(request: Request):
    """Заменить склад и его стартовый набор. Текущие задания и журнал очищаются."""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type not in ("application/json", "application/zip"):
        raise ApiError(415, "unsupported_format", "Выберите JSON или ZIP-архив с CSV")

    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_DATASET_BYTES:
            raise ApiError(413, "dataset_too_large", "Размер загружаемого набора превышает 16 МиБ")
        payload.extend(chunk)
    return await run_in_threadpool(_import_dataset, bytes(payload), media_type)


@app.post("/reset", dependencies=[Depends(auth.warehouse_admin)])
def reset():
    return {
        "ok": True,
        "reset_token": db.reset_data(),
        "message": "Склад сброшен к стартовым данным",
    }
