"""WMS HIH 2026 — сервер: единое состояние склада для десктопа и телефона."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

import db
from addresses import normalize
from voice import parse_address

app = FastAPI(title="WMS HIH 2026", version="0.1.0")

db.ensure()

TASK_SELECT = """
    SELECT t.id, t.type, t.from_address, t.to_address, t.qty, t.status,
           t.created_at, t.done_at, t.scanned_code,
           p.sku, p.name AS product_name, p.barcode
    FROM tasks t
    JOIN products p ON p.id = t.product_id
"""

TYPE_LABELS = {"place": "Размещение", "move": "Перемещение", "pick": "Отбор"}


class TaskIn(BaseModel):
    type: Literal["place", "move", "pick"]
    from_address: str | None = None
    to_address: str | None = None
    sku: str
    qty: int = Field(gt=0)


class ConfirmIn(BaseModel):
    scanned_code: str | None = None
    actual_qty: int | None = None


class VoiceIn(BaseModel):
    text: str


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cell_id(con, address: str) -> int:
    address = normalize(address)
    row = con.execute("SELECT id FROM cells WHERE address = ?", (address,)).fetchone()
    if row is None:
        raise HTTPException(404, f"Ячейка {address} не найдена")
    return row["id"]


def products_in_cell(con, cid: int) -> list[dict]:
    rows = con.execute(
        """SELECT p.sku, p.name, p.barcode, s.qty
           FROM stock s
           JOIN products p ON p.id = s.product_id
           WHERE s.cell_id = ? AND s.qty > 0
           ORDER BY p.name""",
        (cid,),
    ).fetchall()
    return [dict(r) for r in rows]


def add_stock(con, address: str, product_id: int, delta: int) -> None:
    cid = cell_id(con, address)
    current = con.execute(
        "SELECT qty FROM stock WHERE cell_id = ? AND product_id = ?",
        (cid, product_id),
    ).fetchone()
    available = current["qty"] if current else 0
    new_qty = available + delta

    if new_qty < 0:
        raise HTTPException(409, f"Недостаточно остатка: доступно {available}")

    if current:
        con.execute(
            "UPDATE stock SET qty = ? WHERE cell_id = ? AND product_id = ?",
            (new_qty, cid, product_id),
        )
    else:
        con.execute(
            "INSERT INTO stock(cell_id, product_id, qty) VALUES(?, ?, ?)",
            (cid, product_id, new_qty),
        )


def task_payload(con, task_id: int) -> dict:
    row = con.execute(TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Задание не найдено")
    data = dict(row)
    data["type_label"] = TYPE_LABELS[data["type"]]
    return data


@app.get("/")
def root():
    return {"service": "wms", "docs": "/docs", "state": "/state"}


@app.get("/health")
def health():
    return {"ok": True, "service": "wms"}


@app.get("/state")
def state():
    con = db.connect()
    try:
        cells = con.execute("SELECT * FROM cells ORDER BY zone, row, col").fetchall()
        result = []
        for cell in cells:
            rows = products_in_cell(con, cell["id"])
            result.append(
                {
                    "address": cell["address"],
                    "zone": cell["zone"],
                    "row": cell["row"],
                    "col": cell["col"],
                    "total": sum(r["qty"] for r in rows),
                    "rows": rows,
                }
            )
        return {"cells": result}
    finally:
        con.close()


@app.get("/cells/{address}/stock")
def cell_stock(address: str):
    con = db.connect()
    try:
        normalized = normalize(address)
        rows = products_in_cell(con, cell_id(con, normalized))
        return {
            "address": normalized,
            "total": sum(r["qty"] for r in rows),
            "rows": rows,
        }
    finally:
        con.close()


@app.get("/products")
def products(q: str = ""):
    con = db.connect()
    try:
        rows = con.execute(
            """SELECT p.sku, p.name, p.barcode,
                      COALESCE(SUM(CASE WHEN s.qty > 0 THEN s.qty ELSE 0 END), 0) AS total
               FROM products p
               LEFT JOIN stock s ON s.product_id = p.id
               WHERE p.name LIKE ?
               GROUP BY p.id
               ORDER BY p.name""",
            (f"%{q.strip()}%",),
        ).fetchall()
        return {"products": [dict(r) for r in rows]}
    finally:
        con.close()


@app.get("/products/by-code/{code}")
def product_by_code(code: str):
    con = db.connect()
    try:
        row = con.execute(
            "SELECT id, sku, name, barcode FROM products WHERE barcode = ?",
            (code.strip(),),
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"Неизвестный код: {code}")
        return dict(row)
    finally:
        con.close()


@app.post("/tasks", status_code=201)
def create_task(body: TaskIn):
    required = {
        "place": ["to_address"],
        "pick": ["from_address"],
        "move": ["from_address", "to_address"],
    }[body.type]

    for field in required:
        if not getattr(body, field):
            raise HTTPException(400, f"Для операции {TYPE_LABELS[body.type]} нужно поле {field}")

    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        product = con.execute(
            "SELECT id, name FROM products WHERE sku = ?", (body.sku,)
        ).fetchone()
        if product is None:
            raise HTTPException(404, f"Товар {body.sku} не найден")

        for address in (body.from_address, body.to_address):
            if address:
                cell_id(con, address)

        cursor = con.execute(
            """INSERT INTO tasks(type, from_address, to_address, product_id, qty, created_at)
               VALUES(?, ?, ?, ?, ?, ?)""",
            (
                body.type,
                normalize(body.from_address) if body.from_address else None,
                normalize(body.to_address) if body.to_address else None,
                product["id"],
                body.qty,
                now_iso(),
            ),
        )
        task_id = cursor.lastrowid
        con.commit()
        return task_payload(con, task_id)
    except HTTPException:
        con.rollback()
        raise
    finally:
        con.close()


@app.get("/tasks")
def list_tasks(status: str | None = None):
    con = db.connect()
    try:
        if status:
            rows = con.execute(
                TASK_SELECT + " WHERE t.status = ? ORDER BY t.id DESC", (status,)
            ).fetchall()
        else:
            rows = con.execute(TASK_SELECT + " ORDER BY t.id DESC").fetchall()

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


@app.post("/tasks/{task_id}/confirm")
def confirm_task(task_id: int, body: ConfirmIn):
    con = db.connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        task = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise HTTPException(404, "Задание не найдено")

        if task["status"] == "done":
            con.rollback()
            return {
                "ok": False,
                "reason": "already_done",
                "message": "Задание уже выполнено",
                "task": task_id,
            }

        product = con.execute(
            "SELECT * FROM products WHERE id = ?", (task["product_id"],)
        ).fetchone()

        if task["type"] == "pick":
            if not body.scanned_code:
                raise HTTPException(400, "Нужен отсканированный код товара")
            scanned = con.execute(
                "SELECT * FROM products WHERE barcode = ?", (body.scanned_code.strip(),)
            ).fetchone()
            if scanned is None:
                raise HTTPException(409, f"Неизвестный код: {body.scanned_code}")
            if scanned["id"] != product["id"]:
                raise HTTPException(409, f"Это другой товар: {scanned['name']}")

        qty = body.actual_qty if body.actual_qty is not None else task["qty"]
        if qty <= 0:
            raise HTTPException(400, "Количество должно быть положительным")

        if task["type"] == "place":
            add_stock(con, task["to_address"], product["id"], qty)
        elif task["type"] == "pick":
            add_stock(con, task["from_address"], product["id"], -qty)
        else:
            add_stock(con, task["from_address"], product["id"], -qty)
            add_stock(con, task["to_address"], product["id"], qty)

        stamp = now_iso()
        con.execute(
            "UPDATE tasks SET status='done', scanned_code=?, done_at=?, qty=? WHERE id=?",
            (body.scanned_code, stamp, qty, task_id),
        )
        con.execute(
            """INSERT INTO log(task_id, type, from_address, to_address,
                               product_name, qty, ts)
               VALUES(?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                task["type"],
                task["from_address"],
                task["to_address"],
                product["name"],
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
        }
    except HTTPException:
        con.rollback()
        raise
    finally:
        con.close()


@app.get("/log")
def read_log(limit: int = 100):
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT * FROM log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return {"entries": [dict(r) for r in rows]}
    finally:
        con.close()


@app.post("/voice/resolve")
def voice_resolve(body: VoiceIn):
    parsed = parse_address(body.text)
    address = normalize(parsed) if parsed else None

    if address is None:
        return {
            "address": None,
            "total": 0,
            "rows": [],
            "speak": "Не удалось распознать адрес ячейки",
        }

    con = db.connect()
    try:
        cell = con.execute(
            "SELECT id FROM cells WHERE address = ?", (address,)
        ).fetchone()
        if cell is None:
            return {
                "address": address,
                "total": 0,
                "rows": [],
                "speak": f"Ячейка {address} не найдена",
            }
        rows = products_in_cell(con, cell["id"])
    finally:
        con.close()

    total = sum(r["qty"] for r in rows)
    if not rows:
        speak = f"Ячейка {address} пуста"
    elif len(rows) == 1:
        speak = f"В ячейке {address}: {rows[0]['name']}, {rows[0]['qty']} единиц"
    else:
        parts = "; ".join(f"{r['name']}, {r['qty']}" for r in rows)
        speak = f"В ячейке {address}: {parts}"

    return {"address": address, "total": total, "rows": rows, "speak": speak}


@app.post("/reset")
def reset():
    db.reset()
    return {"ok": True, "message": "Склад сброшен к стартовым данным"}
