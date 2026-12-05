"""Приёмочный прогон: демо-сценарий, TC-01…TC-06 и дополнительные проверки."""
from __future__ import annotations

import sys

import requests

BASE = "http://127.0.0.1:8000"
SKU = "SKU-0001"
OTHER_SKU = "SKU-0002"
UNKNOWN_CODE = "2000000009996"
CSV_BAD_CODE = "2000000000013"   # значение из products.csv, его нет на этикетке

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


def products(**params) -> dict:
    return requests.get(f"{BASE}/products", params=params, timeout=5).json()


def sku_total(sku: str) -> int:
    for product in products()["products"]:
        if product["sku"] == sku:
            return product["total"]
    raise AssertionError(f"товара {sku} нет")


def barcode_of(sku: str) -> str:
    for product in products()["products"]:
        if product["sku"] == sku:
            return product["barcode"]
    raise AssertionError(f"товара {sku} нет")


def create(kind: str, qty_: int, frm: str | None = None, to: str | None = None) -> dict:
    response = requests.post(
        f"{BASE}/tasks",
        json={"type": kind, "sku": SKU, "qty": qty_, "from_address": frm, "to_address": to},
        timeout=5,
    )
    response.raise_for_status()
    return response.json()


def confirm(task_id: int, code: str | None = None, address: str | None = None,
            actual: int | None = None):
    payload: dict = {}
    if code is not None:
        payload["scanned_code"] = code
    if address is not None:
        payload["scanned_address"] = address
    if actual is not None:
        payload["actual_qty"] = actual
    return requests.post(f"{BASE}/tasks/{task_id}/confirm", json=payload, timeout=5)


def voice(text: str) -> dict:
    return requests.post(f"{BASE}/voice/resolve", json={"text": text}, timeout=5).json()


def code_of(response) -> str:
    try:
        return response.json().get("code", "")
    except ValueError:
        return ""


def main() -> int:
    requests.post(f"{BASE}/reset", timeout=5).raise_for_status()

    right = barcode_of(SKU)
    other = barcode_of(OTHER_SKU)
    print(f"{SKU}: {right} | {OTHER_SKU}: {other}\n")

    # ---------------------------------------------------------- демо
    check("старт: A-1-1 и A-1-2 пусты", qty("A-1-1") == 0 and qty("A-1-2") == 0)
    check("старт: у SKU-0001 нет остатка", sku_total(SKU) == 0)
    check("старт: 60 товаров с остатком", products(in_stock="true")["count"] == 60,
          str(products(in_stock="true")["count"]))

    confirm(create("place", 10, to="A-1-1")["id"])
    check("размещение: 10 / 0", qty("A-1-1") == 10 and qty("A-1-2") == 0,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    confirm(create("move", 4, frm="A-1-1", to="A-1-2")["id"])
    check("перемещение: 6 / 4", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    pick = create("pick", 3, frm="A-1-2")

    response = confirm(pick["id"], code=other)
    check("TC-02 чужой код отклонён", response.status_code == 409
          and code_of(response) == "wrong_product", response.text)
    check("TC-02 остатки не изменились", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    response = confirm(pick["id"], code=UNKNOWN_CODE)
    check("TC-03 неизвестный код отклонён", response.status_code == 409
          and code_of(response) == "unknown_code", response.text)

    response = confirm(pick["id"], code=right, address="A-1-1")
    check("адрес ячейки проверяется", response.status_code == 409
          and code_of(response) == "wrong_address", response.text)

    response = confirm(pick["id"], code=right, address="A-1-2")
    check("TC-01 код и адрес приняты", response.status_code == 200
          and response.json().get("ok"), response.text)
    check("после отбора: 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    body = response.json()
    check("ответ confirm содержит состояние ячеек",
          isinstance(body.get("cells"), list) and len(body["cells"]) >= 1,
          str([c.get("address") for c in body.get("cells", [])]))

    # ---------------------------------------------------------- синхронизация
    cell = requests.get(f"{BASE}/cells/A-1-1/stock", timeout=5).json()
    answer = voice("остатки в ячейке а 1 1")
    check("TC-06 /state = /cells = голос",
          qty("A-1-1") == cell["total"] == answer["total"] == 6,
          f"state={qty('A-1-1')}, cell={cell['total']}, voice={answer['total']}")
    check("TC-06 адрес распознан", answer["address"] == "A-1-1", answer["speak"])

    # ---------------------------------------------------------- голос
    where = voice("где лежит вода")
    check("голос: интент «где лежит»", where.get("intent") == "where"
          and where.get("sku") == SKU, str(where.get("speak")))
    check("голос: найдена ячейка A-1-1",
          any(loc["address"] == "A-1-1" and loc["qty"] == 6 for loc in where.get("locations", [])),
          str(where.get("locations")))

    noise = voice("привет")
    check("голос: мусор не распознан", noise.get("intent") == "unknown"
          and noise.get("address") is None, noise.get("speak"))

    missing = voice("остатки в ячейке А-9-9")
    check("голос: неизвестная ячейка", missing.get("intent") == "stock"
          and missing.get("address") == "A-9-9" and missing.get("rows") == [],
          missing.get("speak"))

    # ---------------------------------------------------------- подсказки размещения
    suggest = requests.get(f"{BASE}/placement/suggest",
                           params={"sku": SKU, "qty": 5}, timeout=5).json()
    addresses = [item["address"] for item in suggest.get("suggestions", [])]
    check("подсказка размещения предлагает ячейки", len(addresses) > 0, str(addresses[:3]))
    check("подсказка учитывает, где товар уже лежит",
          addresses and suggest["suggestions"][0]["already_here"] > 0,
          str(addresses[:3]))
    check("подсказка не предлагает переполненные ячейки",
          all(item["free"] >= 5 for item in suggest.get("suggestions", [])))

    # ---------------------------------------------------------- сверх остатка и отмена
    over = create("pick", 2, frm="A-1-2")
    response = confirm(over["id"], code=right)
    check("TC-04 отбор сверх остатка отклонён", response.status_code == 409
          and code_of(response) == "insufficient_stock", response.text)
    check("TC-04 остаток остался 1", qty("A-1-2") == 1, str(qty("A-1-2")))

    cancel = requests.post(f"{BASE}/tasks/{over['id']}/cancel", timeout=5)
    check("задание отменяется", cancel.status_code == 200
          and cancel.json().get("status") == "cancelled", cancel.text)
    check("повторная отмена идемпотентна",
          requests.post(f"{BASE}/tasks/{over['id']}/cancel", timeout=5).json().get("already") is True)

    response = confirm(over["id"], code=right)
    check("отменённое задание не выполняется", response.status_code == 409
          and code_of(response) == "task_cancelled", response.text)
    check("остатки после отмены 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # ---------------------------------------------------------- повтор
    body = confirm(pick["id"], code=right, address="A-1-2").json()
    check("TC-05 повтор не меняет остатки",
          body.get("ok") is False and body.get("code") == "already_done", str(body))
    check("TC-05 остатки 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # ---------------------------------------------------------- каталог
    all_products = products()
    check("каталог: 100 товаров", all_products["count"] == 100, str(all_products["count"]))
    check("поиск по названию", products(q="вода")["count"] >= 1)
    check("поиск по SKU", products(q="SKU-0001")["count"] == 1)
    check("поиск по штрихкоду", products(q=right)["count"] == 1)

    printed = requests.get(f"{BASE}/products/by-code/{right}", timeout=5)
    stale = requests.get(f"{BASE}/products/by-code/{CSV_BAD_CODE}", timeout=5)
    check("код с этикетки находится", printed.status_code == 200
          and printed.json()["sku"] == SKU, right)
    check("устаревший код из CSV отсутствует", stale.status_code == 404
          and code_of(stale) == "unknown_code", CSV_BAD_CODE)

    # ---------------------------------------------------------- прочее
    cells = state()["cells"]
    check("в /state есть процент заполнения",
          all("fill_percent" in cell for cell in cells), "fill_percent")

    invalid = requests.post(f"{BASE}/tasks",
                            json={"type": "place", "to_address": "A-1-1", "sku": SKU, "qty": 0},
                            timeout=5)
    check("валидация количества", invalid.status_code == 422
          and code_of(invalid) == "validation_error", invalid.text)

    entries = requests.get(f"{BASE}/log", timeout=5).json()["entries"]
    check("журнал: три успешные операции", len(entries) == 3, f"записей: {len(entries)}")

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        return 1
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
