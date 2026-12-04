"""Генерирует seed.json: 2 зоны, 25 ячеек, 12 товаров, стартовые остатки."""
from __future__ import annotations

import json
import pathlib

BASE = pathlib.Path(__file__).resolve().parent
SEED_PATH = BASE / "seed.json"

NAMES = [
    "Гвоздь 3 мм",
    "Шуруп 4x40",
    "Дюбель 6x40",
    "Саморез 3.5x25",
    "Анкер 10x100",
    "Гайка М8",
    "Шайба М8",
    "Болт М10x60",
    "Изолента ПВХ",
    "Стяжка 200 мм",
    "Уголок 40x40",
    "Петля 80 мм",
]

START_STOCK = [
    {"address": "B-1-1", "sku": "SKU-002", "qty": 20},
    {"address": "B-1-2", "sku": "SKU-009", "qty": 15},
    {"address": "B-1-5", "sku": "SKU-004", "qty": 25},
    {"address": "B-2-1", "sku": "SKU-006", "qty": 40},
    {"address": "B-2-3", "sku": "SKU-011", "qty": 8},
]


def ean13(prefix12: str) -> str:
    """Досчитывает контрольную цифру EAN-13."""
    digits = [int(d) for d in prefix12]
    total = sum(digits[0::2]) + 3 * sum(digits[1::2])
    return prefix12 + str((10 - total % 10) % 10)


def build() -> dict:
    cells = []
    for row in range(1, 4):
        for col in range(1, 6):
            cells.append({"address": f"A-{row}-{col}", "zone": "A", "row": row, "col": col})
    for row in range(1, 3):
        for col in range(1, 6):
            cells.append({"address": f"B-{row}-{col}", "zone": "B", "row": row, "col": col})

    products = [
        {
            "sku": f"SKU-{index:03d}",
            "name": name,
            "barcode": ean13(f"4600000000{index:02d}"),
        }
        for index, name in enumerate(NAMES, start=1)
    ]

    return {"cells": cells, "products": products, "stock": START_STOCK}


if __name__ == "__main__":
    data = build()
    SEED_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"seed.json: {len(data['cells'])} ячеек, {len(data['products'])} товаров")
    for product in data["products"]:
        print(f"  {product['sku']}  {product['barcode']}  {product['name']}")
