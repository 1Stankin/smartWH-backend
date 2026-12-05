# API — WMS HIH 2026

Базовый адрес: `http://<ip-ноутбука>:8000`. Интерактивная версия — `/docs`, схема — `/openapi.json`.

JSON в UTF-8. Ошибки всегда в одном формате:

```json
{"detail": "Это другой товар: Рис длиннозёрный", "code": "wrong_product"}
```

`detail` — текст для человека, `code` — для логики клиента. Опирайтесь на `code`, он не меняется.

| Код | HTTP | Когда |
|---|---|---|
| `validation_error` | 422 | неверные типы, `qty <= 0`, лишние поля |
| `missing_address` | 400 | для операции не хватает адреса |
| `invalid_address` | 400 | адрес не подходит к типу операции |
| `same_address` | 400 | источник и цель перемещения совпадают |
| `code_required` | 400 | отбор без отсканированного кода |
| `scan_empty` | 400 | в запросе скана нет ни кода, ни адреса |
| `cell_not_found` | 404 | ячейки нет |
| `product_not_found` | 404 | товара нет |
| `task_not_found` | 404 | задания нет |
| `unknown_code` | 404 / 409 | штрихкод не найден в каталоге |
| `wrong_product` | 409 | отсканирован другой товар |
| `wrong_address` | 409 | отсканирована другая ячейка |
| `quantity_exceeded` | 409 | фактическое количество больше плана |
| `insufficient_stock` | 409 | не хватает остатка |
| `capacity_exceeded` | 409 | в ячейке не хватает места |
| `task_cancelled` | 409 | задание отменено |
| `already_done` | 200 | задание уже выполнено (`ok: false`) |

## Состояние склада

### `GET /state`

Всё для карты. Клиент ничего не считает.

```json
{
  "cells": [
    {
      "address": "A-1-1", "zone": "A", "aisle": 1, "row": 1, "col": 1,
      "capacity": 100, "kind": "PICK_FACE",
      "total": 10, "fill_percent": 10,
      "rows": [
        {"sku": "SKU-0001", "name": "Вода питьевая", "barcode": "2000000000015",
         "unit": "шт.", "category": "Напитки", "qty": 10, "lot": "LOT-0001"}
      ]
    }
  ]
}
```

- `rows` — только позиции с `qty > 0`;
- `col` — номер стеллажа 1–20, `row` — уровень (в датасете всегда 1);
- `fill_percent` — заполнение от `capacity`, готово для тепловой карты.

### `GET /cells/{address}/stock`

То же, что один элемент `/state`. Адрес принимается в любом регистре, в кириллице и с пробелами вокруг дефисов: `а-1-1`, `A-1-1`, `A - 1 - 1` — одно и то же.

## Товары

### `GET /products?q=&in_stock=&limit=&offset=`

- `q` — подстрока в названии, SKU или штрихкоде;
- `in_stock=true` — только позиции с остатком;
- `limit` (1–500, по умолчанию 100), `offset`.

```json
{"count": 1, "products": [
  {"sku": "SKU-0001", "name": "Вода питьевая", "barcode": "2000000000015",
   "unit": "шт.", "category": "Напитки", "total": 6}
]}
```

`count` — сколько всего подходит под фильтр, до пагинации.

### `GET /products/by-code/{code}`

Товар по отсканированному коду. 404 `unknown_code`, если такого нет.

### `GET /placement/suggest?sku=SKU-0001&qty=5`

Куда положить товар. Сортировка: сначала ячейки, где он уже лежит, затем `PICK_FACE`, затем где больше свободного места.

```json
{"sku": "SKU-0001", "name": "Вода питьевая", "qty": 5,
 "suggestions": [
   {"address": "A-1-2", "zone": "A", "kind": "PICK_FACE",
    "capacity": 100, "used": 1, "free": 99, "already_here": 1}
 ]}
```

## Задания

### `POST /tasks` → 201

```json
{"type": "place", "to_address": "A-1-1", "sku": "SKU-0001", "qty": 10}
{"type": "move",  "from_address": "A-1-1", "to_address": "A-1-2", "sku": "SKU-0001", "qty": 4}
{"type": "pick",  "from_address": "A-1-2", "sku": "SKU-0001", "qty": 3}
```

Обязательные адреса: `place` → `to_address`, `pick` → `from_address`, `move` → оба.
Лишний адрес для типа операции отклоняется: `place` с `from_address` → 400 `invalid_address`.
Перемещение в ту же ячейку запрещено: 400 `same_address`.

```json
{
  "id": 1, "type": "place", "type_label": "Размещение",
  "from_address": null, "to_address": "A-1-1",
  "qty": 10, "status": "new",
  "sku": "SKU-0001", "product_name": "Вода питьевая",
  "barcode": "2000000000015", "unit": "шт.",
  "created_at": "2026-12-05T09:12:00+00:00", "done_at": null,
  "cancelled_at": null, "scanned_code": null, "scanned_address": null
}
```

### `GET /tasks?status=&type=`

Список заданий, новые сверху. `status`: `new`, `done`, `cancelled`. `type`: `place`, `move`, `pick`.

### `GET /tasks/{task_id}`

Одно задание.

### `POST /tasks/{task_id}/scan`

Проверка скана **до** выполнения: показывает, тот ли товар и та ли ячейка. Остатки не меняются.

```json
{"scanned_code": "2000000000015", "scanned_address": "A-1-2"}
```

```json
{
  "ok": true, "task": 3, "match": true,
  "product": {"sku": "SKU-0001", "name": "Вода питьевая",
              "barcode": "2000000000015", "unit": "шт.", "category": "Напитки"},
  "expected_addresses": ["A-1-2"],
  "scanned_address": "A-1-2"
}
```

| Ситуация | Ответ |
|---|---|
| чужой штрихкод | 409 `wrong_product` |
| неизвестный код | 409 `unknown_code` |
| чужая ячейка | 409 `wrong_address` |
| пустой запрос | 400 `scan_empty` |
| задание отменено | 409 `task_cancelled` |
| задание выполнено | 200 `{"ok": false, "code": "already_done"}` |

### `POST /tasks/{task_id}/cancel`

Отменяет незавершённое задание. Идемпотентно.

```json
{"ok": true, "status": "cancelled", "task": 4, "already": false}
```

Если задание уже выполнено — 409 `already_done`.

### `POST /tasks/{task_id}/confirm`

```json
{"scanned_code": "2000000000015", "scanned_address": "A-1-2", "actual_qty": 3}
```

| Поле | Обязательно | Смысл |
|---|---|---|
| `scanned_code` | для `pick` | штрихкод; проверяется всегда, если передан, даже при размещении и перемещении |
| `scanned_address` | нет | адрес с QR ячейки; сверяется с адресом задания |
| `actual_qty` | нет | факт; по умолчанию равно `qty` задания |

Успех:

```json
{
  "ok": true, "task": 3, "type": "pick", "moved": 3, "product": "Вода питьевая",
  "cells": [
    {"address": "A-1-2", "zone": "A", "row": 1, "col": 2, "capacity": 100,
     "kind": "PICK_FACE", "total": 1, "fill_percent": 1, "rows": [...]}
  ]
}
```

`cells` — состояние затронутых ячеек после операции, чтобы клиент обновил карту без лишнего запроса.

| Ситуация | Ответ |
|---|---|
| чужой штрихкод | 409 `wrong_product` |
| неизвестный код | 409 `unknown_code` |
| чужая ячейка | 409 `wrong_address` |
| не хватает остатка | 409 `insufficient_stock` |
| не хватает места в ячейке | 409 `capacity_exceeded` |
| задание отменено | 409 `task_cancelled` |
| задание уже выполнено | 200 `{"ok": false, "code": "already_done"}` |

Повторное подтверждение **не меняет остатки** — гарантия сервера.

## Журнал

### `GET /log?limit=100`

```json
{"entries": [{"id": 3, "task_id": 3, "type": "pick", "from_address": "A-1-2",
              "to_address": null, "product_name": "Вода питьевая", "qty": 3,
              "ts": "2026-12-05T09:20:11+00:00"}]}
```

Новые сверху, время в UTC (ISO 8601). Попадают только успешные операции; отмены и отказы не пишутся.

## Служебное

### `GET /`

Визитка сервиса: имя, версия и ссылки на документацию.

```json
{"service": "wms", "version": "1.0.0", "docs": "/docs", "state": "/state"}
```

### `GET /health`

```json
{"ok": true, "service": "wms"}
```

### `POST /reset`

Пересоздаёт склад из `seed.json`. Вызывать перед каждой демонстрацией.

```json
{"ok": true, "message": "Склад сброшен к стартовым данным"}
```

## Правила для клиентов

1. Никакой арифметики на клиенте: остатки, суммы, проценты — только из `/state`.
2. Проверки дублировать не нужно, решает сервер.
3. Опрос `/state` раз в 1.5–2 с — достаточно.
4. Штрихкод берётся с этикетки, а не из `products.csv`.
5. Ветвление по ошибкам — по полю `code`, не по тексту `detail`.
6. Время из журнала в UTC, форматирование — на клиенте.
7. Лишние поля в теле запроса отклоняются с 422 — отправляйте только описанные поля.
