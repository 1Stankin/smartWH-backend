"""Проверки контракта двух клиентов при смене склада и восстановлении сеанса."""
import asyncio
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

import db
from errors import ApiError
from test_employee_auth import request


class TaskIdentityTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", root / "first.db"))
        db.ensure()
        import main
        self.api = main

    def create(self, address="A-1-1", sku="SKU-0001", token=None):
        draft = self.api.TaskIn(type="place", to_address=address, sku=sku, qty=3)
        return self.api.create_task(draft, warehouse_token=token)

    def test_new_database_reuses_numbers_but_rejects_old_actions(self):
        old = self.create()
        with patch.object(db, "DB_PATH", db.DB_PATH.with_name("second.db")):
            db.ensure()
            new = self.create("A-1-2", "SKU-0002")
            self.assertEqual(old["id"], new["id"])
            self.assertNotEqual(old["task_uid"], new["task_uid"])
            for suffix in ("/scan", "/confirm", "/cancel", ""):
                method = "POST" if suffix else "DELETE"
                path = f"/tasks/{new['id']}{suffix}"
                for uid, expected in ((None, 428), (old["task_uid"], 409)):
                    with self.subTest(path=path, uid=uid):
                        status, body = asyncio.run(request(
                            self.api.app, method, path, {}, None, task_uid=uid,
                        ))
                        self.assertEqual(status, expected, body)
                        if uid:
                            self.assertEqual(body["code"], "stale_task")
            self.assertEqual(self.api.get_task(new["id"]), new)
            self.assertEqual(self.api.cell_stock("A-1-2")["total"], 0)
            with closing(db.connect()) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM log").fetchone()[0], 0)

    def test_completed_record_keeps_plan_and_scan_after_deletion(self):
        t = self.create()
        body = self.api.ConfirmIn(scanned_code=t["barcode"], actual_qty=1, scanned_address="A-1-1")
        self.api.confirm_task(t["id"], body, user=None, task_uid=t["task_uid"])
        self.api.delete_task(t["id"], task_uid=t["task_uid"])
        with closing(db.connect()) as con:
            line = con.execute("SELECT * FROM log").fetchone()
            self.assertEqual((line["qty"], line["planned_qty"], line["task_uid"]), (1, 3, t["task_uid"]))
            self.assertEqual((line["scanned_code"], line["scanned_address"]), (t["barcode"], "A-1-1"))

    def test_stale_creation_and_catalog_generation(self):
        page = self.api.products(q="", limit=10, offset=0)
        token = page["reset_token"]
        self.create(token=token)
        db.reset_data()
        with self.assertRaises(ApiError) as err:
            self.create(token=token)
        self.assertEqual(err.exception.code, "stale_warehouse")
        self.assertEqual(self.api.list_tasks()["tasks"], [])

    def test_conditional_reads_and_history_cursor(self):
        for _ in range(4):
            self.create()
        first = self.api.list_tasks(limit=2)
        self.assertEqual(first["new_count"], 4)
        self.assertTrue(first["has_more"])
        self.create()
        second = self.api.list_tasks(limit=2, before_id=first["next_before_id"])
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_before_id"])
        self.assertEqual([t["id"] for t in first["tasks"] + second["tasks"]], [4, 3, 2, 1])
        headers = {}
        status, result = asyncio.run(request(
            self.api.app, "GET", "/tasks", None, None, response_headers=headers,
        ))
        self.assertEqual((status, len(result["tasks"])), (200, 5))
        etag = headers[b"etag"].decode()
        self.assertEqual(self.api.list_tasks(if_none_match=etag).status_code, 304)
        self.assertEqual(len(self.api.list_tasks(status="done", if_none_match=etag)["tasks"]), 0)
        self.create()
        self.assertEqual(len(self.api.list_tasks(if_none_match=etag)["tasks"]), 6)
        compact = self.api.state(Request({"type": "http", "headers": []}), rows=False)
        req = Request({"type": "http", "headers": [(b"if-none-match", compact.headers["etag"].encode())]})
        full = self.api.state(req, rows=True)
        self.assertEqual(full.status_code, 200)
        self.assertIn("rows", json.loads(full.body)["cells"][0])

    def test_upgrade_v8_preserves_queue_and_journal(self):
        with patch.object(db, "DB_PATH", db.DB_PATH.with_name("v8.db")):
            with closing(db.connect()) as con:
                con.executescript(db.SCHEMA)
                con.executescript(db.ACCOUNT_SCHEMA)
                con.execute("ALTER TABLE tasks ADD COLUMN confirmed_plan_qty INTEGER")
                con.execute("ALTER TABLE products ADD COLUMN source_name TEXT")
                con.execute("PRAGMA user_version = 8")
                con.execute("INSERT INTO products(id, sku, name, barcode) VALUES (1, 'P', 'Вода', '123')")
                con.execute("""INSERT INTO tasks(id,type,product_id,qty,status,created_at,confirmed_plan_qty,scanned_code)
                               VALUES(2,'place',1,2,'done','2026-01-01',5,'123'),
                                     (4,'place',1,1,'new','2026-01-01',NULL,NULL)""")
                con.execute("""INSERT INTO log(task_id,type,product_name,qty,ts)
                               VALUES(2,'place','Вода',2,'2026-01-01')""")
            db.ensure()
            tasks = self.api.list_tasks()["tasks"]
            self.assertEqual([row["id"] for row in tasks], [4, 2])
            self.assertEqual(len({row["task_uid"] for row in tasks}), 2)
            db.ensure()
            self.assertEqual(self.api.list_tasks()["tasks"], tasks)
            with closing(db.connect()) as con:
                row = con.execute("SELECT task_uid,planned_qty,scanned_code FROM log").fetchone()
                self.assertEqual(tuple(row), (tasks[1]["task_uid"], 5, "123"))
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
