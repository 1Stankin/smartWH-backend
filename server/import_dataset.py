"""Импорт официального датасета хакатона в seed.json.

Две правки к исходным CSV:
* в products.csv у 80 из 100 товаров неверная контрольная цифра EAN-13,
  а полосы на печатных этикетках кодируют правильную — цифра пересчитывается;
* объём и вес приписаны механически («Орехи кешью 1 л», «Наушники 1 л») —
  сыпучие переводятся в граммы, жидкости в миллилитры, штучные без размера.
"""
from __future__ import annotations

import csv
import json
import pathlib
import re

from dataset_upload import validate_seed

BASE = pathlib.Path(__file__).resolve().parent
DATA = BASE / "data"
SEED = BASE / "seed.json"
FIXES = BASE / "barcode_fixes.csv"
PRODUCT_FIXES = BASE / "product_fixes.csv"

LIQUID = {
    "Вода питьевая", "Сок яблочный", "Лимонад", "Мыло жидкое", "Гель для душа",
    "Средство для посуды", "Шампунь", "Томаты в собственном соку",
}
SOLID = {
    "Рис длиннозёрный", "Гречка ядрица", "Макароны", "Орехи кешью", "Фасоль красная",
    "Горошек зелёный", "Кукуруза консервированная", "Сахар-песок",
    "Мука пшеничная", "Кофе молотый", "Шоколад молочный", "Печенье овсяное",
    "Крекеры солёные", "Батончик злаковый", "Чай чёрный", "Порошок стиральный",
    "Зубная паста",
}
PIECE = {
    "Бумага А4", "Батарейки AA", "Ручка шариковая", "Кабель USB-C",
    "Салфетки бумажные", "Маркер перманентный", "Лампа LED", "Губки кухонные",
    "Блокнот", "Наушники проводные",
}
PACKED_PIECES = {"Бумага А4", "Батарейки AA", "Салфетки бумажные", "Губки кухонные"}

SIZE_RE = re.compile(r"\s+(\d+(?:[.,]\d+)?)\s*(л|мл|г|кг)$", re.IGNORECASE)
TAG_RE = re.compile(r"\s+(стандарт|эконом)$", re.IGNORECASE)


def _amount(value: str) -> float:
    return float(value.replace(",", "."))


def normalize_product(name: str, unit: str) -> tuple[str, str]:
    """Сыпучее — в граммах, жидкости — в миллилитрах, штучное — без размера."""
    match = SIZE_RE.search(name)
    base = SIZE_RE.sub("", name).strip()
    tag_match = TAG_RE.search(base)
    tag = f" {tag_match.group(1)}" if tag_match else ""
    kind = TAG_RE.sub("", base).strip()

    if kind in PIECE:
        new_unit = "упак." if kind in PACKED_PIECES else "шт."
        return f"{kind}{tag}", new_unit

    if not match:
        return name, ("бут." if kind in LIQUID else "упак." if kind in SOLID else unit)

    value, measure = _amount(match.group(1)), match.group(2).lower()

    if kind in LIQUID:
        millilitres = value * 1000 if measure in ("л", "кг") else value
        return f"{kind} {millilitres:g} мл{tag}", "бут."

    if kind in SOLID:
        grams = value * 1000 if measure in ("л", "кг") else value
        return f"{kind} {grams:g} г{tag}", "упак."

    return name, unit


def ean13_check(payload12: str) -> str:
    digits = [int(ch) for ch in payload12]
    total = sum(digits[0::2]) + 3 * sum(digits[1::2])
    return str((10 - total % 10) % 10)


def fix_barcode(code: str) -> str:
    code = code.strip()
    if len(code) != 13 or not code.isascii() or not code.isdecimal():
        raise ValueError(f"не EAN-13: {code!r}")
    return code[:12] + ean13_check(code[:12])


def read(name: str) -> list[dict]:
    with (DATA / name).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def build() -> dict:
    return build_from_rows(
        read("locations.csv"), read("products.csv"), read("inventory_initial.csv")
    )


def _integer(row: dict, key: str, table: str) -> int:
    try:
        return int(row[key])
    except ValueError as exc:
        raise ValueError(f"{table}, {row['location_id']}: в {key} нужно целое число") from exc


def build_from_rows(locations: list[dict], products: list[dict], inventory: list[dict]) -> dict:
    """Преобразовать строки трёх официальных таблиц по тем же правилам для CLI и API."""
    cells = [
        {
            "address": row["location_id"],
            "zone": row["zone"],
            "aisle": _integer(row, "aisle", "locations.csv"),
            "row": _integer(row, "level", "locations.csv"),
            "col": _integer(row, "rack", "locations.csv"),
            "capacity": _integer(row, "capacity_units", "locations.csv"),
            "kind": row["location_type"],
        }
        for row in locations
    ]

    fixed_products, fixes, product_fixes = [], [], []
    for row in products:
        original = row["barcode"].strip()
        try:
            corrected = fix_barcode(original)
        except ValueError as exc:
            raise ValueError(f"products.csv, {row['sku']}: {exc}") from exc
        if original != corrected:
            fixes.append((row["sku"], original, corrected))

        name, unit = normalize_product(row["product_name"], row["unit"])
        if name != row["product_name"] or unit != row["unit"]:
            product_fixes.append(
                (row["sku"], row["product_name"], row["unit"], unit, name)
            )

        fixed_products.append(
            {
                "sku": row["sku"],
                "name": name,
                "source_name": row["product_name"] if name != row["product_name"] else None,
                "barcode": corrected,
                "unit": unit,
                "category": row["category"],
            }
        )

    stock = [
        {
            "address": row["location_id"],
            "sku": row["sku"],
            "qty": _integer(row, "quantity", "inventory_initial.csv"),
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
        "_product_fixes": product_fixes,
    }


def main() -> None:
    data = build()
    fixes = data.pop("_fixes")
    product_fixes = data.pop("_product_fixes")
    data.update(validate_seed(data))

    SEED.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    with FIXES.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["sku", "barcode_in_csv", "barcode_printed"])
        writer.writerows(fixes)

    with PRODUCT_FIXES.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["sku", "name_in_csv", "unit_in_csv", "unit_fixed", "name_fixed"])
        writer.writerows(product_fixes)

    print(f"seed.json: {len(data['cells'])} ячеек, {len(data['products'])} товаров, "
          f"{len(data['stock'])} строк остатков")
    print(f"исправлено контрольных цифр: {len(fixes)} из {len(data['products'])}")
    print(f"исправлено названий и единиц: {len(product_fixes)}")
    print(f"отчёты: {FIXES.name}, {PRODUCT_FIXES.name}")


if __name__ == "__main__":
    main()
