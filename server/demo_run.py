"""Пошаговый прогон демо-сценария с реальными запросами к API.

Печатает, что отправлено и что ответил сервер, и показывает остатки после
каждого шага. Удобно как репетиция защиты.
"""
from __future__ import annotations

import sys

import requests

BASE = "http://127.0.0.1:8000"
SKU = "SKU-0001"


def section(title: str) -> None:
    print(f"\n{'=' * 62}\n{title}\n{'=' * 62}")


def short(payload: dict, keys: tuple[str, ...]) -> str:
    return ", ".join(f"{k}={payload.get(k)!r}" for k in keys if k in payload)


def state() -> dict:
    return requests.get(f"{BASE}/state", timeout=5).json()


def total(address: str) -> int:
    for cell in state()["cells"]:
        if cell["address"] == address:
            return cell["total"]
    raise AssertionError(address)


def map_line() -> str:
    return f"карта: A-1-1 = {total('A-1-1')} | A-1-2 = {total('A-1-2')}"


def create(kind: str, qty: int, frm: str | None, to: str | None) -> dict:
    body = {"type": kind, "sku": SKU, "qty": qty, "from_address": frm, "to_address": to}
    shown = {k: v for k, v in body.items() if v is not None}
    print(f"  POST /tasks {shown}")
    response = requests.post(f"{BASE}/tasks", json=body, timeout=5)
    payload = response.json()
    print(f"  <- {response.status_code} {short(payload, ('id', 'type_label', 'status', 'qty'))}")
    return payload


def confirm(task_id: int, code: str | None = None, address: str | None = None) -> requests.Response:
    body: dict = {}
    if code:
        body["scanned_code"] = code
    if address:
        body["scanned_address"] = address
    print(f"  POST /tasks/{task_id}/confirm {body or '{}'}")
    response = requests.post(f"{BASE}/tasks/{task_id}/confirm", json=body, timeout=5)
    payload = response.json()
    if response.status_code == 200:
        print(f"  <- 200 {short(payload, ('ok', 'moved', 'product', 'reason', 'message'))}")
    else:
        print(f"  <- {response.status_code} [{payload.get('code')}] {payload.get('detail')}")
    return response


def main() -> int:
    products = requests.get(f"{BASE}/products", timeout=5).json()["products"]
    barcode = {p["sku"]: p["barcode"] for p in products}

    section("Шаг 0. Сброс склада")
    print(requests.post(f"{BASE}/reset", timeout=5).json())
    print(f"  {map_line()}")

    section("Шаг 1. Размещение 10 единиц в A-1-1")
    task = create("place", 10, None, "A-1-1")
    confirm(task["id"])
    print(f"  {map_line()}")

    section("Шаг 2. Перемещение 4 единиц из A-1-1 в A-1-2")
    task = create("move", 4, "A-1-1", "A-1-2")
    confirm(task["id"])
    print(f"  {map_line()}")

    section("Шаг 3. Отбор 3 единиц из A-1-2")
    pick = create("pick", 3, "A-1-2", None)
    print("\n  3a. сначала сканируем чужой товар (SKU-0002)")
    confirm(pick["id"], barcode["SKU-0002"])
    print(f"  {map_line()}  <- остатки не изменились")

    print("\n  3b. теперь правильный код (SKU-0001) и QR ячейки A-1-2")
    confirm(pick["id"], barcode[SKU], "A-1-2")
    print(f"  {map_line()}")

    section("Шаг 4. Проверки на ошибки")
    print("  4a. отбор 2 единиц, когда в ячейке осталась 1")
    over = create("pick", 2, "A-1-2", None)
    confirm(over["id"], barcode[SKU])
    print(f"  {map_line()}")

    print("\n  4b. повторное подтверждение уже выполненного задания")
    confirm(pick["id"], barcode[SKU])
    print(f"  {map_line()}  <- не изменилось")

    print("\n  4c. отмена отклонённого задания")
    cancelled = requests.post(f"{BASE}/tasks/{over['id']}/cancel", timeout=5).json()
    print(f"  <- {cancelled}")
    print("  в очереди кладовщика остались только новые задания")

    section("Шаг 5. Голосовой запрос")
    text = "остатки в ячейке а 1 1"
    print(f'  POST /voice/resolve {{"text": "{text}"}}')
    answer = requests.post(f"{BASE}/voice/resolve", json={"text": text}, timeout=5).json()
    print(f"  <- распознано: {answer['address']} | всего: {answer['total']}")
    for row in answer["rows"]:
        print(f"     {row['name']} — {row['qty']} {row['unit']}")
    print(f"  голосом: «{answer['speak']}»")

    print('\n  второй запрос: "где лежит вода"')
    where = requests.post(f"{BASE}/voice/resolve", json={"text": "где лежит вода"}, timeout=5).json()
    print(f"  <- интент: {where['intent']}, ячейки: {where.get('locations')}")
    print(f"  голосом: «{where['speak']}»")

    section("Шаг 6. Журнал операций")
    entries = requests.get(f"{BASE}/log", timeout=5).json()["entries"]
    for entry in reversed(entries):
        route = f"{entry['from_address'] or '—'} -> {entry['to_address'] or '—'}"
        print(f"  {entry['ts']}  {entry['type']:<6} {route:<18} "
              f"{entry['product_name']} x{entry['qty']}")

    section("Итог")
    ok = total("A-1-1") == 6 and total("A-1-2") == 1
    print(f"  {map_line()}  <- ожидается 6 / 1: {'OK' if ok else 'РАСХОЖДЕНИЕ'}")
    print(f"  записей в журнале: {len(entries)} (ожидается 3)")
    return 0 if ok and len(entries) == 3 else 1


if __name__ == "__main__":
    sys.exit(main())
