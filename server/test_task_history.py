import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import db
from errors import ApiError


class TaskHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "warehouse.db"))
        db.ensure()
        import main
        self.api = main

    def place(self, address):
        return self.api.create_task(self.api.TaskIn(type="place", to_address=address, sku="SKU-0001", qty=8))

    def test_scanned_card_cannot_confirm_a_replacement_after_demo_reset(self):
        old = self.place("A-1-1")
        code = old["barcode"]
        scan = self.api.ScanIn(scanned_code=code)
        self.assertTrue(self.api.scan_task(old["id"], scan, task_uid=old["task_uid"])["ok"])
        db.reset_data()
        new = self.place("A-1-10")
        self.assertGreater(new["id"], old["id"])
        stock = self.api.cell_stock("A-1-10")
        with self.assertRaises(ApiError) as failed_scan:
            self.api.scan_task(old["id"], scan, task_uid=old["task_uid"])
        with self.assertRaises(ApiError) as failed_confirm:
            self.api.confirm_task(old["id"], self.api.ConfirmIn(actual_qty=3, scanned_code=code), user=None, task_uid=old["task_uid"])
        for error in (failed_scan.exception, failed_confirm.exception):
            self.assertEqual((error.status_code, error.code), (404, "task_not_found"))
        self.assertEqual(self.api.get_task(new["id"])["status"], "new")
        self.assertEqual(self.api.cell_stock("A-1-10"), stock)
        with closing(db.connect()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM log").fetchone()[0], 0)

    def test_partial_confirmation_preserves_plan_in_card_list_and_retry(self):
        task = self.place("A-1-1")
        self.assertEqual((task["qty"], task["planned_qty"], task["actual_qty"]), (8, 8, None))
        request = self.api.ConfirmIn(actual_qty=3)
        self.assertEqual(self.api.confirm_task(task["id"], request, user=None, task_uid=task["task_uid"])["moved"], 3)
        self.assertEqual(self.api.confirm_task(task["id"], request, user=None, task_uid=task["task_uid"])["code"], "already_done")
        for closed in (self.api.get_task(task["id"]), self.api.list_tasks(status="done")["tasks"][0]):
            self.assertEqual((closed["qty"], closed["planned_qty"], closed["actual_qty"]), (3, 8, 3))
        self.assertEqual(self.api.cell_stock("A-1-1")["total"], 3)
        with closing(db.connect()) as con:
            self.assertEqual([row["qty"] for row in con.execute("SELECT qty FROM log")], [3])

    def test_v6_migration_preserves_known_quantities_for_each_status(self):
        with patch.object(db, "DB_PATH", db.DB_PATH.with_name("old.db")):
            with closing(db.connect()) as con:
                con.executescript(db.SCHEMA)
                con.executescript(db.ACCOUNT_SCHEMA)
                con.execute("PRAGMA user_version = 6")
                con.execute("INSERT INTO products(id, sku, name, barcode) VALUES (1, 'SKU', 'Товар', '123')")
                con.executemany(
                    "INSERT INTO tasks(type, product_id, qty, status, created_at) VALUES ('place', 1, ?, ?, '2026-01-01')",
                    [(8, "new"), (5, "cancelled"), (3, "done")],
                )
            db.ensure()
            db.ensure()
            tasks = self.api.list_tasks()["tasks"]
            self.assertEqual(
                {t["status"]: (t["qty"], t["planned_qty"], t["actual_qty"]) for t in tasks},
                {"new": (8, 8, None), "cancelled": (5, 5, None), "done": (3, None, 3)},
            )
