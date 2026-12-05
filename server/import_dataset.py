"""Импорт официального датасета хакатона в seed.json.

Ключевой момент: в products.csv у 80 из 100 товаров неверная контрольная
цифра EAN-13, а полосы на печатных этикетках кодируют правильную.
Поэтому цифра пересчитывается заново — иначе сканер вернёт код, которого
нет в базе.
"""
from __future__ import annotations

import csv
import json
import pathlib

BASE = pathlib.Path(__file__).resolve().parent
DATA = BASE / "data"
SEED = BASE / "seed.json"
FIXES = BASE / "barcode_fixes.csv"


def ean13_check(payload12: str) -> str:
    digits = [int(ch) for ch in payload12]
    total = sum(digits[0::2]) + 3 * sum(digits[1::2])
    return str((10 - total % 10) % 10)


def fix_barcode(code: str) -> str:
    code = code.strip()
    if len(code) != 13 or not code.isdigit():
        raise ValueError(f"не EAN-13: {code!r}")
    return code[:12] + ean13_check(code[:12])


def read(name: str) -> list[dict]:
    with (DATA / name).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def build() -> dict:
    locations = read("locations.csv")
    products = read("products.csv")
    inventory = read("inventory_initial.csv")

    cells = [
        {
            "address": row["location_id"],
            "zone": row["zone"],
            "aisle": int(row["aisle"]),
            "row": int(row["level"]),
            "col": int(row["rack"]),
            "capacity": int(row["capacity_units"]),
            "kind": row["location_type"],
        }
        for row in locations
    ]

    fixed_products, fixes = [], []
    for row in products:
        original = row["barcode"].strip()
        corrected = fix_barcode(original)
        if original != corrected:
            fixes.append((row["sku"], original, corrected))
        fixed_products.append(
            {
                "sku": row["sku"],
                "name": row["product_name"],
                "barcode": corrected,
                "unit": row["unit"],
                "category": row["category"],
            }
        )

    stock = [
        {
            "address": row["location_id"],
            "sku": row["sku"],
            "qty": int(row["quantity"]),
            "lot": row["lot"],
            "updated_at": row["updated_at"],
        }
        for row in inventory
    ]

    return {
        "source": "wms_hackathon_dataset",
        "cells": cells,
        "products": fixed_products,
        "stock": stock,
        "_fixes": fixes,
    }


def main() -> None:
    data = build()
    fixes = data.pop("_fixes")

    SEED.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    with FIXES.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["sku", "barcode_in_csv", "barcode_printed"])
        writer.writerows(fixes)

    print(f"seed.json: {len(data['cells'])} ячеек, {len(data['products'])} товаров, "
          f"{len(data['stock'])} строк остатков")
    print(f"исправлено контрольных цифр: {len(fixes)} из {len(data['products'])}")
    print(f"отчёт по правкам: {FIXES.name}")


if __name__ == "__main__":
    main()
