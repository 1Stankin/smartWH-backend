"""Приёмочный прогон контрольного сценария кейса против запущенного сервера."""
from __future__ import annotations

import sys

import requests

BASE = "http://127.0.0.1:8000"
SKU = "SKU-001"

failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"[{'OK  ' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(name)


def state() -> dict:
    response = requests.get(f"{BASE}/state", timeout=5)
    response.raise_for_status()
    return response.json()


def qty(address: str) -> int:
    for cell in state()["cells"]:
        if cell["address"] == address:
            return cell["total"]
    raise AssertionError(f"ячейки {address} нет в /state")


def barcode_of(sku: str) -> str:
    products = requests.get(f"{BASE}/products", timeout=5).json()["products"]
    for product in products:
        if product["sku"] == sku:
            return product["barcode"]
    raise AssertionError(f"товара {sku} нет")


def create(kind: str, qty_: int, frm: str | None = None, to: str | None = None) -> int:
    response = requests.post(
        f"{BASE}/tasks",
        json={"type": kind, "sku": SKU, "qty": qty_, "from_address": frm, "to_address": to},
        timeout=5,
    )
    response.raise_for_status()
    return response.json()["id"]


def confirm(task_id: int, code: str | None = None, actual: int | None = None):
    payload: dict = {}
    if code is not None:
        payload["scanned_code"] = code
    if actual is not None:
        payload["actual_qty"] = actual
    return requests.post(f"{BASE}/tasks/{task_id}/confirm", json=payload, timeout=5)


def main() -> int:
    requests.post(f"{BASE}/reset", timeout=5).raise_for_status()

    right = barcode_of(SKU)
    wrong = barcode_of("SKU-002")
    print(f"код товара {SKU}: {right}, чужой: {wrong}\n")

    check("старт: A-1-1 и A-1-2 пусты", qty("A-1-1") == 0 and qty("A-1-2") == 0)

    # 1. размещение
    confirm(create("place", 10, to="A-1-1"))
    check("после размещения 10 / 0", qty("A-1-1") == 10 and qty("A-1-2") == 0,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # 2. перемещение
    confirm(create("move", 4, frm="A-1-1", to="A-1-2"))
    check("после перемещения 6 / 4", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # 3. отбор с чужим кодом
    pick = create("pick", 3, frm="A-1-2")
    response = confirm(pick, code=wrong)
    check("чужой код отклонён", response.status_code == 409, response.text)
    check("остатки не изменились после отказа", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # 4. отбор с правильным кодом
    response = confirm(pick, code=right)
    check("правильный код принят", response.status_code == 200 and response.json()["ok"])
    check("после отбора 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # 5. голос
    for phrase in ("остатки в ячейке А-1-1", "остатки в ячейке а 1 1", "а один один"):
        answer = requests.post(f"{BASE}/voice/resolve", json={"text": phrase}, timeout=5).json()
        check(f"голос: «{phrase}»", answer["address"] == "A-1-1" and answer["total"] == 6,
              answer["speak"])
    answer = requests.post(f"{BASE}/voice/resolve", json={"text": "привет"}, timeout=5).json()
    check("голос: мусор не распознан", answer["address"] is None and "speak" in answer)
    answer = requests.post(f"{BASE}/voice/resolve", json={"text": "остатки в ячейке А-9-9"},
                           timeout=5).json()
    check("голос: неизвестная ячейка", answer["address"] == "A-9-9" and answer["rows"] == [],
          answer["speak"])

    # 6. отбор сверх остатка
    over = create("pick", 2, frm="A-1-2")
    response = confirm(over, code=right)
    check("отбор сверх остатка отклонён", response.status_code == 409, response.text)
    check("остатки прежние 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # 7. повторное подтверждение
    response = confirm(pick, code=right)
    body = response.json()
    check("повторное подтверждение без изменений",
          body.get("ok") is False and body.get("reason") == "already_done", str(body))
    check("остатки после повтора 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # 8. журнал
    entries = requests.get(f"{BASE}/log", timeout=5).json()["entries"]
    check("в журнале три операции", len(entries) == 3, f"записей: {len(entries)}")

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        return 1
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
