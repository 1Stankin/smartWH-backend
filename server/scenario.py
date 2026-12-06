"""Приёмочный прогон: демо-сценарий, TC-01…TC-06 и дополнительные проверки."""
from __future__ import annotations

import os
import sys

import requests

BASE = os.environ.get("WMS_BASE", "http://127.0.0.1:8000")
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


def task_headers(task: dict) -> dict:
    return {"X-Task-Uid": task["task_uid"]}


def confirm(task: dict, code: str | None = None, address: str | None = None,
            actual: int | None = None):
    payload: dict = {}
    if code is not None:
        payload["scanned_code"] = code
    if address is not None:
        payload["scanned_address"] = address
    if actual is not None:
        payload["actual_qty"] = actual
    return requests.post(f"{BASE}/tasks/{task['id']}/confirm", headers=task_headers(task), json=payload, timeout=5)


def scan(task: dict, code: str | None = None, address: str | None = None):
    payload: dict = {}
    if code is not None:
        payload["scanned_code"] = code
    if address is not None:
        payload["scanned_address"] = address
    return requests.post(f"{BASE}/tasks/{task['id']}/scan", headers=task_headers(task), json=payload, timeout=5)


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

    # ---------------------------------------------------------- кэш состояния
    first_state = requests.get(f"{BASE}/state", timeout=5)
    etag = first_state.headers.get("etag", "")
    check("в /state есть версия и ETag", bool(etag) and "version" in first_state.json(), etag)
    cached = requests.get(f"{BASE}/state", headers={"If-None-Match": etag}, timeout=5)
    check("неизменённый склад отдаётся как 304 без тела",
          cached.status_code == 304 and cached.content == b"",
          f"{cached.status_code}, {len(cached.content)} байт")

    compact = requests.get(f"{BASE}/state", params={"rows": "false"}, timeout=5).json()
    check("компактный /state без списка товаров",
          all("rows" not in c and "skus" in c for c in compact["cells"]),
          str(list(compact["cells"][0])[:8]))

    # ---------------------------------------------------------- демо
    check("старт: A-1-1 и A-1-2 пусты", qty("A-1-1") == 0 and qty("A-1-2") == 0)
    check("старт: у SKU-0001 нет остатка", sku_total(SKU) == 0)
    check("старт: 60 товаров с остатком", products(in_stock="true")["count"] == 60,
          str(products(in_stock="true")["count"]))

    spaced = requests.post(
        f"{BASE}/tasks",
        json={"type": "place", "to_address": "A-1-1", "sku": f" {SKU} ", "qty": 1},
        timeout=5,
    )
    check("SKU с пробелами принимается", spaced.status_code == 201, spaced.text)

    changed = requests.get(f"{BASE}/state", headers={"If-None-Match": etag}, timeout=5)
    check("после нового задания ETag меняется",
          changed.status_code == 200 and changed.headers.get("etag") != etag,
          f"{changed.status_code}, {changed.headers.get('etag')}")

    confirm(create("place", 10, to="A-1-1"))
    check("размещение: 10 / 0", qty("A-1-1") == 10 and qty("A-1-2") == 0,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    confirm(create("move", 4, frm="A-1-1", to="A-1-2"))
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
        headers=task_headers(place_with_code),
        json={"scanned_code": other},
        timeout=5,
    )
    check("размещение с чужим кодом отклонено",
          response.status_code == 409 and code_of(response) == "wrong_product", response.text)

    pick = create("pick", 3, frm="A-1-2")

    # Проверка скана до подтверждения — ничего не меняет
    ok_scan = scan(pick, code=right, address="A-1-2")
    check("скан: товар и адрес совпали",
          ok_scan.status_code == 200 and ok_scan.json().get("match") is True, ok_scan.text)

    bad_scan = scan(pick, code=other)
    check("скан: чужой товар отклонён",
          bad_scan.status_code == 409 and code_of(bad_scan) == "wrong_product", bad_scan.text)

    unknown_scan = scan(pick, code=UNKNOWN_CODE)
    check("скан: неизвестный код отклонён",
          unknown_scan.status_code == 409 and code_of(unknown_scan) == "unknown_code",
          unknown_scan.text)

    addr_scan = scan(pick, address="A-1-1")
    check("скан: чужая ячейка отклонена",
          addr_scan.status_code == 409 and code_of(addr_scan) == "wrong_address", addr_scan.text)

    empty_scan = scan(pick)
    check("скан: пустой запрос отклонён",
          empty_scan.status_code == 400 and code_of(empty_scan) == "scan_empty", empty_scan.text)

    check("скан не изменил остатки", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    response = confirm(pick, code=other)
    check("TC-02 чужой код отклонён", response.status_code == 409
          and code_of(response) == "wrong_product", response.text)
    check("TC-02 остатки не изменились", qty("A-1-1") == 6 and qty("A-1-2") == 4,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    response = confirm(pick, code=UNKNOWN_CODE)
    check("TC-03 неизвестный код отклонён", response.status_code == 409
          and code_of(response) == "unknown_code", response.text)

    response = confirm(pick, code=right, address="A-1-1")
    check("адрес ячейки проверяется", response.status_code == 409
          and code_of(response) == "wrong_address", response.text)

    response = confirm(pick, code=right, address="A-1-2")
    check("TC-01 код и адрес приняты", response.status_code == 200
          and response.json().get("ok"), response.text)
    check("после отбора: 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    extra = create("pick", 1, frm="A-1-2")
    exceeded = confirm(extra, code=right, actual=5)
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
    response = confirm(over, code=right)
    check("TC-04 отбор сверх остатка отклонён", response.status_code == 409
          and code_of(response) == "insufficient_stock", response.text)
    check("TC-04 остаток остался 1", qty("A-1-2") == 1, str(qty("A-1-2")))

    # переполнение вместимости проверяется уже при создании
    overflow = requests.post(
        f"{BASE}/tasks",
        json={"type": "place", "to_address": "B-1-13", "sku": SKU, "qty": 500},
        timeout=5,
    )
    check("переполнение ячейки отклонено при создании",
          overflow.status_code == 409 and code_of(overflow) == "capacity_exceeded",
          overflow.text)
    check("остаток в B-1-13 не появился", qty("B-1-13") == 0, str(qty("B-1-13")))

    # два задания на размещение в сумме больше ёмкости — замечание с доски
    first = create("place", 60, to="B-1-13")
    second = requests.post(
        f"{BASE}/tasks",
        json={"type": "place", "to_address": "B-1-13", "sku": SKU, "qty": 50},
        timeout=5,
    )
    check("сумма открытых заданий учитывается",
          second.status_code == 409 and code_of(second) == "capacity_exceeded",
          second.text)

    exact = create("place", 40, to="B-1-13")
    check("ровно в ёмкость вместе с открытым заданием проходит", exact["qty"] == 40,
          str(exact["id"]))

    cell = next(c for c in state()["cells"] if c["address"] == "B-1-13")
    check("клиент видит резерв и свободное место",
          cell["reserved"] == 100 and cell["free"] == 0,
          f"reserved={cell['reserved']}, free={cell['free']}")

    for task in (first, exact):
        requests.post(f"{BASE}/tasks/{task['id']}/cancel", headers=task_headers(task), timeout=5).raise_for_status()
    cell = next(c for c in state()["cells"] if c["address"] == "B-1-13")
    check("после отмены резерв снят", cell["reserved"] == 0 and cell["free"] == 100,
          f"reserved={cell['reserved']}, free={cell['free']}")
    freed = create("place", 100, to="B-1-13")
    check("после отмены отложенный объём освобождает место", freed["qty"] == 100)
    requests.post(f"{BASE}/tasks/{freed['id']}/cancel", headers=task_headers(freed), timeout=5).raise_for_status()

    # ---------------------------------------------------------- удаление задания
    removable = create("place", 30, to="B-1-13")
    reserved = next(c for c in state()["cells"] if c["address"] == "B-1-13")["reserved"]
    deleted = requests.delete(f"{BASE}/tasks/{removable['id']}", headers=task_headers(removable), timeout=5)
    check("новое задание удаляется",
          deleted.status_code == 200 and deleted.json().get("deleted") == removable["id"],
          deleted.text)
    check("удаление снимает резерв",
          reserved == 30
          and next(c for c in state()["cells"] if c["address"] == "B-1-13")["reserved"] == 0,
          f"до {reserved}, после 0")
    check("удалённого задания нет в списке",
          all(t["id"] != removable["id"]
              for t in requests.get(f"{BASE}/tasks", timeout=5).json()["tasks"]))
    again = requests.delete(f"{BASE}/tasks/{removable['id']}", headers=task_headers(removable), timeout=5)
    check("повторное удаление идемпотентно",
          again.status_code == 200 and again.json().get("already") is True, again.text)

    cancel = requests.post(f"{BASE}/tasks/{over['id']}/cancel", headers=task_headers(over), timeout=5)
    check("задание отменяется", cancel.status_code == 200
          and cancel.json().get("status") == "cancelled", cancel.text)
    check("повторная отмена идемпотентна",
          requests.post(f"{BASE}/tasks/{over['id']}/cancel", headers=task_headers(over), timeout=5).json().get("already") is True)

    response = confirm(over, code=right)
    check("отменённое задание не выполняется", response.status_code == 409
          and code_of(response) == "task_cancelled", response.text)
    check("остатки после отмены 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")

    # ---------------------------------------------------------- повтор
    body = confirm(pick, code=right, address="A-1-2").json()
    check("TC-05 повтор не меняет остатки",
          body.get("ok") is False and body.get("code") == "already_done", str(body))
    check("TC-05 остатки 6 / 1", qty("A-1-1") == 6 and qty("A-1-2") == 1,
          f"{qty('A-1-1')} / {qty('A-1-2')}")
    check("журнал: отказы и повтор не добавили записей",
          requests.get(f"{BASE}/log", timeout=5).json()["count"] == 3,
          str(requests.get(f'{BASE}/log', timeout=5).json()["count"]))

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

    log_all = requests.get(f"{BASE}/log", timeout=5).json()
    check("журнал: общее количество", log_all["count"] == 3, str(log_all["count"]))
    check("журнал: тип с подписью, SKU и единица",
          all(e.get("type_label") and e.get("sku") and e.get("unit")
              for e in log_all["entries"]), str(log_all["entries"][0]))

    rows = {entry["type"]: entry for entry in log_all["entries"]}
    check("журнал: размещение 10 в A-1-1",
          rows.get("place", {}).get("to_address") == "A-1-1"
          and rows["place"]["qty"] == 10 and rows["place"]["sku"] == SKU,
          str(rows.get("place")))
    check("журнал: перемещение 4 из A-1-1 в A-1-2",
          rows.get("move", {}).get("from_address") == "A-1-1"
          and rows["move"]["to_address"] == "A-1-2" and rows["move"]["qty"] == 4,
          str(rows.get("move")))
    check("журнал: отбор 3 из A-1-2",
          rows.get("pick", {}).get("from_address") == "A-1-2"
          and rows["pick"]["to_address"] is None and rows["pick"]["qty"] == 3,
          str(rows.get("pick")))

    by_task = requests.get(f"{BASE}/log", params={"task_id": pick["id"]}, timeout=5).json()
    check("журнал: фильтр по заданию",
          by_task["count"] == 1 and by_task["entries"][0]["task_id"] == pick["id"],
          str(by_task["count"]))

    by_type = requests.get(f"{BASE}/log", params={"type": "move"}, timeout=5).json()
    check("журнал: фильтр по типу",
          by_type["count"] == 1 and by_type["entries"][0]["type"] == "move",
          str(by_type["count"]))

    by_addr = requests.get(f"{BASE}/log", params={"address": "а-1-2"}, timeout=5).json()
    check("журнал: фильтр по адресу в кириллице", by_addr["count"] == 2, str(by_addr["count"]))

    page = requests.get(f"{BASE}/log", params={"limit": 1, "offset": 1}, timeout=5).json()
    check("журнал: пагинация", page["count"] == 3 and len(page["entries"]) == 1,
          f"count={page['count']}, на странице={len(page['entries'])}")

    bad_time = requests.get(f"{BASE}/log", params={"since": "вчера"}, timeout=5)
    check("журнал: кривая дата отклонена",
          bad_time.status_code == 400 and code_of(bad_time) == "invalid_time", bad_time.text)

    stock = requests.get(f"{BASE}/products/{SKU}/stock", timeout=5).json()
    check("остаток по SKU: две ячейки",
          stock["total"] == 7 and len(stock["locations"]) == 2, str(stock["total"]))
    check("остаток по SKU: адреса",
          [item["address"] for item in stock["locations"]] == ["A-1-1", "A-1-2"])

    missing_stock = requests.get(f"{BASE}/products/NOPE/stock", timeout=5)
    check("остаток по неизвестному SKU",
          missing_stock.status_code == 404 and code_of(missing_stock) == "product_not_found",
          missing_stock.text)

    # ---------------------------------------------------------- переполнение при перемещении
    fill = create("place", 96, to="B-1-13")
    confirm(fill)
    check("ячейка B-1-13 заполнена до 96", qty("B-1-13") == 96, str(qty("B-1-13")))

    move_over = requests.post(
        f"{BASE}/tasks",
        json={"type": "move", "from_address": "A-1-1", "to_address": "B-1-13",
              "sku": SKU, "qty": 6},
        timeout=5,
    )
    check("перемещение с переполнением отклонено при создании",
          move_over.status_code == 409 and code_of(move_over) == "capacity_exceeded",
          move_over.text)
    check("источник не изменился", qty("A-1-1") == 6, str(qty("A-1-1")))
    check("цель не изменилась", qty("B-1-13") == 96, str(qty("B-1-13")))

    # ---------------------------------------------------------- удаление выполненного
    log_before = requests.get(f"{BASE}/log", timeout=5).json()["count"]
    removed_done = requests.delete(f"{BASE}/tasks/{pick['id']}", headers=task_headers(pick), timeout=5)
    check("выполненное задание удаляется", removed_done.status_code == 200, removed_done.text)
    check("удаление выполненного не меняет остатки",
          qty("A-1-1") == 6 and qty("A-1-2") == 1, f"{qty('A-1-1')} / {qty('A-1-2')}")
    check("журнал сохранил записи",
          requests.get(f"{BASE}/log", timeout=5).json()["count"] == log_before,
          f"было {log_before}")
    check("удалённого выполненного нет в списке",
          all(t["id"] != pick["id"]
              for t in requests.get(f"{BASE}/tasks", timeout=5).json()["tasks"]))

    # ---------------------------------------------------------- сброс
    token_before = state().get("reset_token")
    check("в /state есть токен сброса", bool(token_before), str(token_before))

    reset = requests.post(f"{BASE}/reset", timeout=5)
    reset.raise_for_status()
    token_after = state().get("reset_token")
    check("токен сброса изменился после сброса",
          bool(token_after) and token_after != token_before,
          f"{token_before} → {token_after}")
    check("токен вернулся и в ответе /reset",
          reset.json().get("reset_token") == token_after, reset.text)
    check("сброс очищает задания и журнал",
          requests.get(f"{BASE}/tasks", timeout=5).json()["tasks"] == []
          and requests.get(f"{BASE}/log", timeout=5).json()["count"] == 0)
    check("после сброса ячейки пусты", qty("A-1-1") == 0 and qty("B-1-13") == 0,
          f"{qty('A-1-1')} / {qty('B-1-13')}")

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        return 1
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
