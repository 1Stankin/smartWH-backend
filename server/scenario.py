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




def scan(task_id: int, code: str | None = None, address: str | None = None):
    payload: dict = {}
    if code is not None:
        payload["scanned_code"] = code
    if address is not None:
        payload["scanned_address"] = address
    return requests.post(f"{BASE}/tasks/{task_id}/scan", json=payload, timeout=5)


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

    # Логические ограничения при создании задания
    response = requests.post(
        f"{BASE}/tasks",
        json={"type": "move", "from_address": "A-1-1", "to_address": "A-1-1",
              "sku": SKU, "qty": 1},
        timeout=5,
    )
    check("перемещение в ту же ячейку запрещено",
          response.status_code == 400 and code_of(response) == "same_address", response.text)

    response = requests.post(
        f"{BASE}/tasks",
        json={"type": "place", "from_address": "A-1-1", "to_address": "A-1-1",
              "sku": SKU, "qty": 1},
        timeout=5,
    )
    check("лишний адрес в размещении отклонён",
          response.status_code == 400 and code_of(response) == "invalid_address", response.text)

    response = requests.post(
        f"{BASE}/tasks",
        json={"type": "place", "to_address": "A-1-1", "sku": SKU, "qty": 1, "foo": "bar"},
        timeout=5,
    )
    check("лишнее поле в задании отклонено",
          response.status_code == 422 and code_of(response) == "validation_error", response.text)

    # код проверяется и при размещении, если передан
    place_with_code = create("place", 1, to="B-1-1")
    response = requests.post(
        f"{BASE}/tasks/{place_with_code['id']}/confirm",
        json={"scanned_code": other},
        timeout=5,
    )
    check("размещение с чужим кодом отклонено",
          response.status_code == 409 and code_of(response) == "wrong_product", response.text)

    pick = create("pick", 3, frm="A-1-2")

    # Проверка скана до подтверждения — ничего не меняет
    ok_scan = scan(pick["id"], code=right, address="A-1-2")
    check("скан: товар и адрес совпали",
          ok_scan.status_code == 200 and ok_scan.json().get("match") is True, ok_scan.text)

    bad_scan = scan(pick["id"], code=other)
    check("скан: чужой товар отклонён",
          bad_scan.status_code == 409 and code_of(bad_scan) == "wrong_product", bad_scan.text)

    unknown_scan = scan(pick["id"], code=UNKNOWN_CODE)
    check("скан: неизвестный код отклонён",
          unknown_scan.status_code == 409 and code_of(unknown_scan) == "unknown_code",
          unknown_scan.text)

    addr_scan = scan(pick["id"], address="A-1-1")
    check("скан: чужая ячейка отклонена",
          addr_scan.status_code == 409 and code_of(addr_scan) == "wrong_address", addr_scan.text)

    empty_scan = scan(pick["id"])
    check("скан: пустой запрос отклонён",
          empty_scan.status_code == 400 and code_of(empty_scan) == "scan_empty", empty_scan.text)

    check("скан не изменил остатки", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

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

    extra = create("pick", 1, frm="A-1-2")
    exceeded = confirm(extra["id"], code=right, actual=5)
    check("факт больше плана отклонён",
          exceeded.status_code == 409 and code_of(exceeded) == "quantity_exceeded",
          exceeded.text)
    check("остатки после отказа не изменились",
          qty("A-1-1") == 6 and qty("A-1-2") == 1, f"{qty('A-1-1')} / {qty('A-1-2')}")

    body = response.json()
    check("ответ confirm содержит состояние ячеек",
          isinstance(body.get("cells"), list) and len(body["cells"]) >= 1,
          str([c.get("address") for c in body.get("cells", [])]))

    # ---------------------------------------------------------- синхронизация
    cell = requests.get(f"{BASE}/cells/A-1-1/stock", timeout=5).json()
    check("TC-06 /state = /cells",
          qty("A-1-1") == cell["total"] == 6,
          f"state={qty('A-1-1')}, cell={cell['total']}")
    check("TC-06 адрес в ответе", cell["address"] == "A-1-1")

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

    # переполнение вместимости
    overflow = create("place", 500, to="B-1-13")
    response = confirm(overflow["id"])
    check("переполнение ячейки отклонено", response.status_code == 409
          and code_of(response) == "capacity_exceeded", response.text)
    check("остаток в B-1-13 не появился", qty("B-1-13") == 0, str(qty("B-1-13")))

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

    spaced = requests.get(f"{BASE}/cells/ A - 1 - 1 /stock", timeout=5)
    check("адрес с пробелами нормализуется",
          spaced.status_code == 200 and spaced.json()["address"] == "A-1-1", spaced.text)

    bad_filter = requests.get(f"{BASE}/tasks", params={"status": "weird"}, timeout=5)
    check("неизвестный статус отклонён", bad_filter.status_code == 422, bad_filter.text)

    bad_log = requests.get(f"{BASE}/log", params={"limit": 0}, timeout=5)
    check("limit=0 в журнале отклонён", bad_log.status_code == 422, bad_log.text)

    invalid = requests.post(f"{BASE}/tasks",
                            json={"type": "place", "to_address": "A-1-1", "sku": SKU, "qty": 0},
                            timeout=5)
    check("валидация количества", invalid.status_code == 422
          and code_of(invalid) == "validation_error", invalid.text)

    entries = requests.get(f"{BASE}/log", timeout=5).json()["entries"]
    check("журнал: три успешные операции", len(entries) == 3, f"записей: {len(entries)}")

    # ---------------------------------------------------------- переполнение при перемещении
    fill = create("place", 96, to="B-1-13")
    confirm(fill["id"])
    check("ячейка B-1-13 заполнена до 96", qty("B-1-13") == 96, str(qty("B-1-13")))

    move_over = create("move", 6, frm="A-1-1", to="B-1-13")
    response = confirm(move_over["id"])
    check("перемещение с переполнением отклонено",
          response.status_code == 409 and code_of(response) == "capacity_exceeded",
          response.text)
    check("откат: источник не изменился", qty("A-1-1") == 6, str(qty("A-1-1")))
    check("откат: цель не изменилась", qty("B-1-13") == 96, str(qty("B-1-13")))

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        return 1
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
