import copy
import io
import json
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from dataset_upload import CSV_COLUMNS, parse_dataset

BASE = Path(__file__).parent


def json_dataset(data):
    return parse_dataset(json.dumps(data, ensure_ascii=False).encode(), "application/json")


def make_zip(files):
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return content.getvalue()


class DatasetUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        seed = json.loads((BASE / "seed.json").read_bytes())
        cls.expected = {key: seed[key] for key in ("cells", "products", "stock")}
        cls.csv = {name: (BASE / "data" / name).read_bytes() for name in CSV_COLUMNS}

    def test_seed_csv_selection_and_nested_zip_match_official_dataset(self):
        csv_text = {key: value.decode("utf-8") for key, value in self.csv.items()}
        nested = {f"датасет/data/{name}": value for name, value in self.csv.items()}
        nested["датасет/data/labels/by-cell.pdf"] = b"ignored"
        self.assertEqual(self.expected, json_dataset(self.expected))
        self.assertEqual(self.expected, json_dataset({"csv": csv_text}))
        self.assertEqual(self.expected, parse_dataset(make_zip(nested), "application/zip"))

    def test_unreachable_and_duplicate_stock_rejected(self):
        changed = copy.deepcopy(self.expected)
        changed["stock"][0]["sku"] = "SKU-ABSENT"
        with self.assertRaisesRegex(ValueError, "SKU-ABSENT"):
            json_dataset(changed)
        changed["stock"] = [dict(self.expected["stock"][0])] * 2
        with self.assertRaisesRegex(ValueError, "Повторяющийся остаток"):
            json_dataset(changed)

    def test_json_preserves_barcode_and_normalizes_cell_references(self):
        data = {
            "cells": [{"address": " а - 1 - 1 ", "zone": "A", "row": 1, "col": 1}],
            "products": [{"sku": "PRODUCT", "barcode": "001", "name": "Коробка"}],
            "stock": [{"address": "А-1-1", "sku": "PRODUCT", "qty": 2}],
        }
        out = json_dataset(data)
        self.assertEqual("001", out["products"][0]["barcode"])
        self.assertEqual("A-1-1", out["cells"][0]["address"])
        self.assertEqual("A-1-1", out["stock"][0]["address"])
        data["cells"].append(dict(data["cells"][0], address="A-1-1"))
        with self.assertRaisesRegex(ValueError, "Повторяющийся адрес"):
            json_dataset(data)

    def test_invalid_stock_quantity_and_capacity_overflow(self):
        changed = copy.deepcopy(self.expected)
        for qty in (-1, True, 1.5, "12", 2**31):
            with self.subTest(qty=qty), self.assertRaisesRegex(ValueError, "stock.0.qty"):
                changed["stock"][0]["qty"] = qty
                json_dataset(changed)
        changed["stock"][0]["qty"] = 100
        with self.assertRaisesRegex(ValueError, "вместимость"):
            json_dataset(changed)

    def test_missing_header_empty_inventory_and_unreadable_utf8(self):
        values = {key: data.decode("utf-8-sig") for key, data in self.csv.items()}
        values["inventory_initial.csv"] = values["inventory_initial.csv"].splitlines()[0]
        self.assertEqual([], json_dataset({"csv": values})["stock"])
        values["inventory_initial.csv"] = "sku"
        with self.assertRaisesRegex(ValueError, "inventory_initial.csv"):
            json_dataset({"csv": values})
        with self.assertRaisesRegex(ValueError, "products.csv.*UTF-8"):
            parse_dataset(make_zip(dict(self.csv, **{"products.csv": b"\xff"})), "application/zip")

    def test_zip_ambiguity_and_missing_companion_files(self):
        files = dict(self.csv)
        files["another/products.csv"] = files.pop("products.csv")
        with self.assertRaisesRegex(ValueError, "в одной папке"):
            parse_dataset(make_zip(files), "application/zip")
        files["products.csv"] = files["another/products.csv"]
        with self.assertRaisesRegex(ValueError, "несколько файлов products.csv"):
            parse_dataset(make_zip(files), "application/zip")
        with self.assertRaisesRegex(ValueError, "отсутствуют файлы"):
            parse_dataset(make_zip({"other.txt": "empty"}), "application/zip")

    def test_compressed_csvs_obey_expanded_size_limit(self):
        compressed = make_zip(self.csv)
        with patch("dataset_upload.MAX_DATASET_BYTES", len(compressed) + 10):
            with self.assertRaisesRegex(ValueError, "распакованных CSV"):
                parse_dataset(compressed, "application/zip")


if __name__ == "__main__":
    unittest.main()
