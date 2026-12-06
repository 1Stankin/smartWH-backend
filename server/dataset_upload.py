"""Подготовка загруженного датасета до замены состояния склада."""
from __future__ import annotations

import csv
import io
import json
import lzma
import re
import zipfile
import zlib
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from addresses import normalize
from inventory import MAX_INT

MAX_DATASET_BYTES = 16 * 1024 * 1024
CSV_COLUMNS = {
    "locations.csv": {"location_id", "zone", "aisle", "rack", "level", "capacity_units", "location_type"},
    "products.csv": {"sku", "product_name", "category", "unit", "barcode"},
    "inventory_initial.csv": {"location_id", "sku", "quantity", "lot", "updated_at"},
}

# Те же типы QR, что в Android LabelMode и InviteCode.
CELL_LABEL = re.compile(r"[A-Z]-[0-9]+-[0-9]+")
INVITATION_LABEL = re.compile(r"smartwh:invite:v1:[0-9A-F]{12}")

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Address = Annotated[Text, AfterValidator(normalize)]
Position = Annotated[int, Field(ge=1, le=MAX_INT)]
Quantity = Annotated[int, Field(ge=0, le=MAX_INT)]


class SeedRow(BaseModel):
    model_config = ConfigDict(strict=True)


class SeedCell(SeedRow):
    address: Address
    zone: Text
    aisle: Position = 1
    row: Position
    col: Position
    capacity: Quantity = 0
    kind: Text = "PICK_FACE"


class SeedProduct(SeedRow):
    sku: Text
    name: Text
    source_name: Text | None = None
    barcode: Text
    unit: Text = "шт."
    category: str = ""


class SeedStock(SeedRow):
    address: Address
    sku: Text
    qty: Quantity
    lot: str | None = None
    updated_at: str | None = None


class DatasetSeed(BaseModel):
    cells: list[SeedCell] = Field(min_length=1)
    products: list[SeedProduct] = Field(min_length=1)
    stock: list[SeedStock]


class CsvFiles(BaseModel):
    locations: str = Field(alias="locations.csv")
    products: str = Field(alias="products.csv")
    inventory: str = Field(alias="inventory_initial.csv")


class CsvDataset(BaseModel):
    csv: CsvFiles


def _csv_rows(name: str, content: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(content.removeprefix("\ufeff"), newline=""), strict=True)
    try:
        columns = reader.fieldnames or []
        missing = CSV_COLUMNS[name].difference(columns)
        if missing:
            raise ValueError(f"{name}: отсутствуют столбцы {', '.join(sorted(missing))}")
        if len(set(columns)) != len(columns):
            raise ValueError(f"{name}: повторяющиеся имена столбцов")
        rows = []
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{name}, строка {reader.line_num}: число полей отличается от заголовка")
            rows.append(row)
        return rows
    except csv.Error as exc:
        raise ValueError(f"{name}, строка {reader.line_num}: некорректный CSV") from exc


def _zip_csv(payload: bytes) -> dict[str, str]:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = {}
            parents = set()
            for entry in archive.infolist():
                path = PurePosixPath(entry.filename)
                name = path.name
                if entry.is_dir() or name not in CSV_COLUMNS:
                    continue
                if name in entries:
                    raise ValueError(f"В ZIP найдено несколько файлов {name}; выберите один набор")
                entries[name] = entry
                parents.add(path.parent)
            missing = CSV_COLUMNS.keys() - entries.keys()
            if missing:
                raise ValueError(f"В ZIP отсутствуют файлы: {', '.join(sorted(missing))}")
            if len(parents) != 1:
                raise ValueError("Все три CSV должны находиться в одной папке ZIP")
            if sum(entry.file_size for entry in entries.values()) > MAX_DATASET_BYTES:
                raise ValueError("Общий размер распакованных CSV превышает 16 МиБ")
            files = {}
            for name, entry in entries.items():
                try:
                    files[name] = archive.read(entry).decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"{name}: сохраните CSV в кодировке UTF-8") from exc
            return files
    except (zipfile.BadZipFile, RuntimeError, EOFError, OSError, zlib.error, lzma.LZMAError) as exc:
        raise ValueError("Не удалось прочитать ZIP. Проверьте целостность архива и отсутствие пароля") from exc


def _validation_message(exc: ValidationError) -> str:
    error = exc.errors(include_url=False, include_input=False)[0]
    where = ".".join(str(key) for key in error["loc"]) or "датасет"
    messages = {
        "missing": "обязательное поле отсутствует",
        "int_type": "ожидается целое число",
        "string_type": "ожидается строка",
        "string_too_short": "значение не может быть пустым",
        "list_type": "ожидается массив",
        "model_type": "ожидается объект",
        "too_short": "добавьте хотя бы одну запись",
        "greater_than_equal": f"минимальное значение {error.get('ctx', {}).get('ge')}",
        "less_than_equal": f"максимальное значение {MAX_INT}",
    }
    return f"{where}: {messages.get(error['type'], 'некорректное значение')}"


def _check_path_segment(value: str, field: str) -> None:
    if value in (".", "..") or "/" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{field}: значение недоступно по адресу API")


def _validate_references(seed: DatasetSeed) -> None:
    capacities = {}
    for cell in seed.cells:
        if not CELL_LABEL.fullmatch(cell.address):
            raise ValueError(f"Адрес ячейки {cell.address}: ожидается буква зоны и два числа, например A-1-1")
        if cell.address in capacities:
            raise ValueError(f"Повторяющийся адрес ячейки: {cell.address}")
        capacities[cell.address] = cell.capacity

    skus, barcodes = set(), set()
    for product in seed.products:
        _check_path_segment(product.sku, "SKU")
        if product.sku == "by-code":
            raise ValueError("SKU by-code зарезервирован для поиска товара по коду")
        _check_path_segment(product.barcode, f"Штрихкод товара {product.sku}")
        if CELL_LABEL.fullmatch(product.barcode) or INVITATION_LABEL.fullmatch(product.barcode):
            raise ValueError(f"Код товара {product.sku} совпадает с форматом ячейки или приглашения")
        if product.sku in skus:
            raise ValueError(f"Повторяющийся SKU: {product.sku}")
        if product.barcode in barcodes:
            raise ValueError(f"Повторяющийся штрихкод: {product.barcode}")
        skus.add(product.sku)
        barcodes.add(product.barcode)

    positions = set()
    used = {}
    for item in seed.stock:
        if item.address not in capacities:
            raise ValueError(f"Остаток {item.sku}: неизвестная ячейка {item.address}")
        if item.sku not in skus:
            raise ValueError(f"Остаток в {item.address}: неизвестный SKU {item.sku}")
        position = (item.address, item.sku)
        if position in positions:
            raise ValueError(f"Повторяющийся остаток: {item.sku} в {item.address}")
        positions.add(position)
        used[item.address] = used.get(item.address, 0) + item.qty
        if capacities[item.address] and used[item.address] > capacities[item.address]:
            raise ValueError(f"Начальный остаток превышает вместимость ячейки {item.address}")
    if sum(used.values()) > MAX_INT or sum(capacities.values()) > MAX_INT:
        raise ValueError(f"Суммарные остатки и вместимость должны помещаться в диапазон 0…{MAX_INT}")


def validate_seed(data: object) -> dict:
    """Проверить и нормализовать склад до записи в seed.json или замены базы."""
    try:
        seed = DatasetSeed.model_validate(data)
    except ValidationError as exc:
        raise ValueError(_validation_message(exc)) from exc
    _validate_references(seed)
    return seed.model_dump()


def parse_dataset(payload: bytes, media_type: str) -> dict:
    """Вернуть проверенные ячейки, товары и остатки, готовые для одной транзакции."""
    if len(payload) > MAX_DATASET_BYTES:
        raise ValueError("Размер датасета превышает 16 МиБ")
    if media_type == "application/zip":
        data = {"csv": _zip_csv(payload)}
    elif media_type == "application/json":
        try:
            data = json.loads(payload.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ValueError("Не удалось прочитать JSON. Проверьте синтаксис и кодировку UTF-8") from exc
    else:
        raise ValueError("Поддерживаются application/json и application/zip")
    if isinstance(data, dict) and "csv" in data:
        from import_dataset import build_from_rows

        try:
            files = CsvDataset.model_validate(data, strict=True).csv
        except ValidationError as exc:
            raise ValueError(_validation_message(exc)) from exc
        data = build_from_rows(
            _csv_rows("locations.csv", files.locations),
            _csv_rows("products.csv", files.products),
            _csv_rows("inventory_initial.csv", files.inventory),
        )
    return validate_seed(data)
