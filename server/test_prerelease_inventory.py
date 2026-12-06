import io
import json
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import db
from dataset_upload import parse_dataset
from errors import ApiError
from inventory import MAX_INT, apply_movement


class InventoryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "inventory.db"))
        db.ensure()
        self.con = self.enterContext(closing(db.connect()))
        self.con.execute("BEGIN IMMEDIATE")
        self.product = self.con.execute("SELECT id FROM products WHERE sku='SKU-0002'").fetchone()[0]

    def post(self, kind, qty, source=None, target=None):
        task = self.con.execute(
            "SELECT ? AS type, ? AS from_address, ? AS to_address", (kind, source, target)
        ).fetchone()
        apply_movement(self.con, task, self.product, qty)

    def stock(self, address):
        row = self.con.execute(
            """SELECT qty, lot FROM stock JOIN cells ON cells.id=stock.cell_id
               WHERE address=? AND product_id=?""", (address, self.product)
        ).fetchone()
        return tuple(row) if row else (0, None)

    def test_move_retains_lot_and_restock_does_not_reuse_it(self):
        self.post("move", 7, "A-1-3", "A-1-1")
        self.assertEqual(self.stock("A-1-3"), (10, "LOT-0002"))
        self.assertEqual(self.stock("A-1-1"), (7, "LOT-0002"))
        self.post("move", 10, "A-1-3", "A-1-1")
        self.assertEqual(self.stock("A-1-1"), (17, "LOT-0002"))
        self.assertEqual(self.stock("A-1-3"), (0, None))
        self.post("place", 5, target="A-1-3")
        self.assertEqual(self.stock("A-1-3"), (5, None))
        self.post("pick", 17, source="A-1-1")
        self.assertEqual(self.stock("A-1-1"), (0, None))

    def test_unknown_and_mixed_lots_do_not_claim_a_single_origin(self):
        self.post("move", 7, "A-1-3", "A-1-1")
        self.con.execute(
            "UPDATE stock SET lot='LOT-OTHER' WHERE cell_id=(SELECT id FROM cells WHERE address='A-1-1')"
        )
        self.post("move", 3, "A-1-3", "A-1-1")
        self.assertEqual(self.stock("A-1-1"), (10, None))
        self.post("place", 1, target="A-1-3")
        self.assertEqual(self.stock("A-1-3"), (8, None))

    def test_rejected_moves_preserve_quantities_and_lots(self):
        self.con.execute("UPDATE cells SET capacity=2 WHERE address='A-1-1'")
        for qty, target, error in (
            (3, "A-1-1", "capacity_exceeded"), (18, "A-1-2", "insufficient_stock"),
            (1, "A-1-3", "same_address"), (1, "Z-9-9", "cell_not_found"),
        ):
            with self.subTest(target=target), self.assertRaises(ApiError) as caught:
                self.post("move", qty, "A-1-3", target)
            self.assertEqual(caught.exception.code, error)
            self.assertEqual(self.stock("A-1-3"), (17, "LOT-0002"))

    def test_global_limit_allows_internal_moves_and_rejects_extra_unit(self):
        self.con.execute("DELETE FROM stock WHERE product_id != ?", (self.product,))
        self.con.execute("UPDATE cells SET capacity=0")
        self.con.execute("UPDATE stock SET qty=?", (MAX_INT - 1,))
        self.post("place", 1, target="A-1-3")
        with self.assertRaises(ApiError) as full_cell:
            self.post("place", 1, target="A-1-3")
        self.assertEqual(full_cell.exception.code, "capacity_exceeded")
        self.post("move", 1, "A-1-3", "A-1-1")
        with self.assertRaises(ApiError) as full_warehouse:
            self.post("place", 1, target="A-1-2")
        self.assertEqual(full_warehouse.exception.code, "capacity_exceeded")
        self.assertEqual(self.stock("A-1-3")[0], MAX_INT - 1)
        self.assertEqual(self.stock("A-1-1")[0], 1)
        self.assertEqual(self.stock("A-1-2")[0], 0)


class ImportLabelTests(unittest.TestCase):
    def parse(self, address=" а - 1 - 1 ", sku="В 12.т", barcode="001"):
        data = {
            "cells": [{"address": address, "zone": "A", "row": 1, "col": 1}],
            "products": [{"sku": sku, "name": "Сок / 0,5 л", "barcode": barcode}],
            "stock": [{"sku": sku, "address": address, "qty": 1}],
        }
        return parse_dataset(json.dumps(data).encode(), "application/json")

    def test_normalize_addresses_and_preserve_other_identifiers(self):
        data = self.parse()
        self.assertEqual(data["stock"][0]["address"], "A-1-1")
        self.assertEqual(data["products"][0]["sku"], "В 12.т")
        self.assertEqual(data["products"][0]["barcode"], "001")
        self.assertEqual(self.parse(barcode="QR:товар-1")["products"][0]["barcode"], "QR:товар-1")

    def test_refuse_unreachable_ids_and_reserved_scanner_formats(self):
        for field, values in {
            "address": ("A/1/1", "A_1_1", "AA-1-1", "1-2-3"),
            "sku": ("В-1/2", "..", "by-code", "ab\ncd"),
            "barcode": ("12/34", ".", "A-1-2", "smartwh:invite:v1:ABCDEF123456"),
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.parse(**{field: value})

    def test_csv_and_zip_validate_before_import(self):
        files = {
            "locations.csv": "location_id,zone,aisle,rack,level,capacity_units,location_type\nA/1/1,A,1,1,1,100,PICK_FACE",
            "products.csv": "sku,product_name,category,unit,barcode\nSKU,Книга,Книги,шт.,2000000000015",
            "inventory_initial.csv": "location_id,sku,quantity,lot,updated_at\n",
        }
        with self.assertRaisesRegex(ValueError, "Адрес ячейки"):
            parse_dataset(json.dumps({"csv": files}).encode(), "application/json")
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            for name, text in files.items():
                zipped.writestr(f"склад/{name}", text)
        with self.assertRaisesRegex(ValueError, "Адрес ячейки"):
            parse_dataset(archive.getvalue(), "application/zip")
