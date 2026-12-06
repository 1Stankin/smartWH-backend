import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import db
from starlette.requests import Request


class DatasetStoreTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "warehouse.db"))
        db.ensure()
        self.dataset = {
            "cells": [{"address": "Z-1-1", "zone": "Z", "row": 1, "col": 1}],
            "products": [{"sku": "ITEM", "name": "Планшет", "barcode": "111"}],
            "stock": [{"address": "Z-1-1", "sku": "ITEM", "qty": 7}],
        }

    def create_task_and_log(self):
        with closing(db.connect()) as con:
            task_id = con.execute(
                """INSERT INTO tasks(type, product_id, qty, created_at)
                   SELECT 'place', MIN(id), 1, '2026-01-01' FROM products"""
            ).lastrowid
            con.execute(
                """INSERT INTO log(task_id, type, product_name, qty, ts)
                   VALUES(?, 'place', 'Товар', 1, '2026-01-01')""", (task_id,),
            )
            return task_id

    def test_import_persists_baseline_and_keeps_old_ids_retired(self):
        old_task = self.create_task_and_log()
        token = db.reset_data(self.dataset)
        with closing(db.connect()) as con:
            self.assertEqual(db.reset_token(con), token)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM log").fetchone()[0], 0)
            con.execute("UPDATE stock SET qty = 2")
        new_task = self.create_task_and_log()
        self.assertGreater(new_task, old_task)

        with patch.object(db, "SEED_PATH", db.DB_PATH.with_name("unavailable.json")):
            db.ensure()
            with closing(db.connect()) as con:
                self.assertEqual(con.execute("SELECT qty FROM stock").fetchone()[0], 2)
            new_token = db.reset_data()
        self.assertNotEqual(token, new_token)
        with closing(db.connect()) as con:
            self.assertEqual(con.execute("SELECT qty FROM stock").fetchone()[0], 7)
            self.assertEqual(con.execute("SELECT sku FROM products").fetchone()[0], "ITEM")
        self.assertGreater(self.create_task_and_log(), new_task)

    def test_failed_insert_restores_current_state_and_baseline(self):
        token = db.reset_data(self.dataset)
        task = self.create_task_and_log()
        with closing(db.connect()) as con:
            version = db.state_version(con)
            con.execute("UPDATE stock SET qty = 3")
        duplicate = dict(self.dataset, products=self.dataset["products"] * 2)
        with self.assertRaises(sqlite3.IntegrityError):
            db.reset_data(duplicate)
        with closing(db.connect()) as con:
            self.assertEqual(db.reset_token(con), token)
            self.assertEqual(db.state_version(con), version)
            self.assertEqual(con.execute("SELECT id FROM tasks").fetchone()[0], task)
            self.assertEqual(con.execute("SELECT task_id FROM log").fetchone()[0], task)
            self.assertEqual(con.execute("SELECT qty FROM stock").fetchone()[0], 3)
        db.reset_data()
        with closing(db.connect()) as con:
            self.assertEqual(con.execute("SELECT qty FROM stock").fetchone()[0], 7)

    def test_export_current_stock_and_reimport(self):
        import main

        self.dataset["products"].append({"sku": "EMPTY", "barcode": "002", "name": "Книга"})
        db.reset_data(self.dataset)
        task = self.create_task_and_log()
        with closing(db.connect()) as con:
            token = db.reset_token(con)
            con.execute("UPDATE stock SET qty = 2, lot = 'П-1', updated_at = '2026-01-02'")

        response = main.export_dataset()
        snapshot = json.loads(response.body)
        self.assertEqual(set(snapshot), {"cells", "products", "stock"})
        self.assertEqual([p["barcode"] for p in snapshot["products"]], ["111", "002"])
        self.assertEqual(snapshot["stock"], [{
            "address": "Z-1-1", "sku": "ITEM", "qty": 2,
            "lot": "П-1", "updated_at": "2026-01-02",
        }])
        with closing(db.connect()) as con:
            self.assertEqual(db.reset_token(con), token)
            self.assertEqual(con.execute("SELECT id FROM tasks").fetchone()[0], task)
            self.assertEqual(con.execute("SELECT task_id FROM log").fetchone()[0], task)

        result = main._import_dataset(response.body, "application/json")
        self.assertEqual(result.units, 2)
        self.assertEqual(json.loads(main.export_dataset().body), snapshot)

    def test_map_in_progress_sees_one_dataset(self):
        # main initializes its database on import, after setUp selects the temporary file.
        import main

        request = Request({"type": "http", "headers": []})
        original = json.loads(main.state(request).body)
        read_version = db.state_version

        def import_during_read(con):
            version = read_version(con)
            db.reset_data(self.dataset)
            return version

        with patch.object(db, "state_version", side_effect=import_during_read):
            overlapping = json.loads(main.state(request).body)
        self.assertEqual(overlapping, original)
        current = json.loads(main.state(request).body)
        self.assertEqual([cell["address"] for cell in current["cells"]], ["Z-1-1"])
        self.assertNotEqual(current["reset_token"], original["reset_token"])


if __name__ == "__main__":
    unittest.main()
