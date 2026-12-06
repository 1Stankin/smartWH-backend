"""HTTP contract for desktop accounts and existing mobile warehouse operations."""
import asyncio
import base64
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import db


async def request(app, method, path, body, token, *, response_headers=None, task_uid=None):
    """Call the ASGI app directly, including routing, validation and dependencies."""
    headers = [(b"content-type", b"application/json")]
    if task_uid:
        headers.append((b"x-task-uid", task_uid.encode()))
    if token:
        headers.append((b"authorization", b"Bearer " + token.encode()))
    scope = {
        "type": "http", "method": method, "path": path, "query_string": b"",
        "headers": headers, "scheme": "http", "server": ("localhost", 80),
        "client": ("127.0.0.1", 12345), "http_version": "1.1",
    }
    events = []
    response_done = asyncio.Event()
    request_read = False

    async def receive():
        nonlocal request_read
        if request_read:
            await response_done.wait()
            return {"type": "http.disconnect"}
        request_read = True
        return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b""}

    async def send(event):
        events.append(event)
        if event["type"] == "http.response.body" and not event.get("more_body"):
            response_done.set()

    await app(scope, receive, send)
    payload = b"".join(event["body"] for event in events if event["type"] == "http.response.body")
    if response_headers is not None:
        response_headers.update(events[0]["headers"])
    return events[0]["status"], json.loads(payload) if payload else None


class EmployeeAuthTests(unittest.TestCase):
    password = "test-passphrase-42"
    task = {"type": "place", "sku": "SKU-0001", "to_address": "A-1-1", "qty": 1}

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(directory) / "warehouse.db"))
        db.ensure()
        import main
        self.app = main.app

    def call(self, method, path, body=None, token=None, *, status=None, task_uid=None):
        actual, result = asyncio.run(request(self.app, method, path, body, token, task_uid=task_uid))
        if status is None:
            self.assertTrue(200 <= actual < 300, (method, path, actual, result))
        else:
            self.assertEqual(actual, status, (method, path, result))
        return result

    def bootstrap(self):
        from auth import create_admin
        create_admin("chief", "Начальник", self.password)
        session = self.call("POST", "/auth/login", {"login": "chief", "password": self.password})
        self.assertEqual(session["role"], "admin")
        self.assertEqual(session["login"], "chief")
        self.assertIsNotNone(datetime.fromisoformat(session["expires_at"]).tzinfo)
        return session["token"]

    def invite(self, admin):
        return self.call("POST", "/employees/invitations", {}, admin)

    def registration(self, code, login="operator"):
        return {"code": code, "login": login, "name": "Кладовщик", "password": self.password}

    def test_employee_directory_only_lists_registered_employees_for_admin(self):
        path = "/employees"
        self.call("GET", path, status=401)
        admin = self.bootstrap()
        pending = self.invite(admin)
        self.assertEqual(self.call("GET", path, token=admin), {"employees": []})
        for login, name in (("tanya", "Татьяна"), ("anna2", "Анна"), ("anna1", "Анна")):
            code = pending["code"] if login == "tanya" else self.invite(admin)["code"]
            employee = self.call("POST", "/auth/register", dict(self.registration(code, login), name=name))
        self.call("GET", path, token=employee["token"], status=403)
        headers = {}
        status, result = asyncio.run(request(self.app, "GET", path, None, admin, response_headers=headers))
        self.assertEqual(status, 200)
        self.assertEqual(headers.get(b"cache-control"), b"no-store")
        self.assertEqual(result, {"employees": [
            {"name": "Анна", "login": "anna1"}, {"name": "Анна", "login": "anna2"},
            {"name": "Татьяна", "login": "tanya"},
        ]})
        self.call("POST", "/auth/logout", token=admin)
        self.call("GET", path, token=admin, status=401)

    @unittest.skipUnless(shutil.which("zbarimg"), "zbarimg is required for independent QR decoding")
    def test_scanned_invitation_registers_once_with_the_same_code(self):
        invite = self.invite(self.bootstrap())
        self.assertRegex(invite["code"], r"^[A-F0-9]{12}$")
        image = base64.b64decode(invite["qr_png_base64"], validate=True)
        self.assertTrue(image.startswith(b"\x89PNG\r\n\x1a\n"))
        with tempfile.TemporaryDirectory() as directory:
            png = Path(directory) / "invitation.png"
            png.write_bytes(image)
            scan = subprocess.run(
                ["zbarimg", "--quiet", "--raw", str(png)],
                capture_output=True, check=True, timeout=10,
            ).stdout.decode("ascii").splitlines()
        self.assertEqual(scan, [f"smartwh:invite:v1:{invite['code']}"])
        scanned_code = scan[0].removeprefix("smartwh:invite:v1:")
        session = self.call("POST", "/auth/register", self.registration(scanned_code))
        self.assertEqual(session["role"], "employee")
        replay = self.call("POST", "/auth/register", self.registration(invite["code"], "other"), status=400)
        self.assertEqual(replay["code"], "invalid_code")

    def test_registration_accepts_code_grouped_as_in_desktop(self):
        admin = self.bootstrap()
        code = self.invite(admin)["code"]
        grouped = " ".join(code[i:i + 4] for i in range(0, len(code), 4))
        session = self.call("POST", "/auth/register", self.registration(grouped.lower()))
        self.assertEqual(session["role"], "employee")
        replay = self.call("POST", "/auth/register", self.registration(code, "other"), status=400)
        self.assertEqual(replay["code"], "invalid_code")

    def test_registration_login_logout_and_reset(self):
        self.call("POST", "/employees/invitations", {}, status=401)
        admin = self.bootstrap()
        invite = self.invite(admin)
        self.assertIsNotNone(datetime.fromisoformat(invite["expires_at"]).tzinfo)
        session = self.call("POST", "/auth/register", self.registration(invite["code"]))
        self.assertEqual(session["role"], "employee")
        self.assertEqual(session["name"], "Кладовщик")
        self.assertEqual(session["login"], "operator")
        self.assertIsNotNone(datetime.fromisoformat(session["expires_at"]).tzinfo)
        self.call("POST", "/employees/invitations", {}, session["token"], status=403)
        self.call("POST", "/reset", token=admin)
        db.ensure()
        credentials = {"login": "operator", "password": self.password}
        self.call("POST", "/auth/login", dict(credentials, password="wrong-password"), status=401)
        self.assertEqual(self.call("POST", "/auth/login", credentials)["name"], "Кладовщик")
        self.call("POST", "/auth/logout", token=admin)
        self.call("POST", "/employees/invitations", {}, admin, status=401)

    def test_code_is_single_use_and_duplicate_login_does_not_consume_it(self):
        code = self.invite(self.bootstrap())["code"]
        forged = dict(self.registration(code), role="admin")
        rejected = self.call("POST", "/auth/register", forged, status=422)
        self.assertNotIn(self.password, json.dumps(rejected))
        self.assertNotIn(code, json.dumps(rejected))
        self.call("POST", "/auth/register", self.registration(code, "chief"), status=409)
        self.call("POST", "/auth/register", self.registration(code))
        replay = self.call("POST", "/auth/register", self.registration(code, "another"), status=400)
        self.assertEqual(replay["code"], "invalid_code")
        self.call("POST", "/auth/login", {"login": "another", "password": self.password}, status=401)

    def test_only_one_concurrent_registration_can_redeem_a_code(self):
        code = self.invite(self.bootstrap())["code"]

        async def register_both():
            return await asyncio.gather(*(
                request(self.app, "POST", "/auth/register", self.registration(code, login), None)
                for login in ("operator1", "operator2")
            ))

        responses = asyncio.run(register_both())
        self.assertEqual(sum(200 <= status < 300 for status, _ in responses), 1)
        self.assertEqual([body["code"] for status, body in responses if status == 400], ["invalid_code"])

    def test_expired_code_is_rejected(self):
        invite = self.invite(self.bootstrap())
        expired = datetime.fromisoformat(invite["expires_at"]).timestamp() + 1
        with patch("auth.time.time", return_value=expired):
            error = self.call("POST", "/auth/register", self.registration(invite["code"]), status=400)
        self.assertEqual(error["code"], "invalid_code")
        self.call("POST", "/auth/login", {"login": "operator", "password": self.password}, status=401)

    def test_admin_gating_preserves_legacy_android_operations(self):
        self.call("POST", "/tasks", self.task)
        admin = self.bootstrap()
        token = self.call("POST", "/auth/register", self.registration(self.invite(admin)["code"]))["token"]
        task = self.call("POST", "/tasks", self.task, admin)
        task_id = task["id"]
        task_path = f"/tasks/{task_id}"
        protected = [
            ("POST", "/tasks", self.task), ("POST", task_path + "/cancel", None),
            ("DELETE", task_path, None), ("POST", "/dataset/import", {}), ("POST", "/reset", None),
        ]
        for method, path, body in protected:
            with self.subTest(path=path):
                self.call(method, path, body, status=401)
                self.call(method, path, body, token, status=403)
        self.call("GET", "/tasks")
        self.call("GET", "/cells/A-1-1/stock")
        scan = {"scanned_code": "2000000000015", "scanned_address": "A-1-1"}
        self.assertTrue(self.call("POST", task_path + "/scan", scan, task_uid=task["task_uid"])["match"])
        self.assertTrue(self.call("POST", task_path + "/confirm", scan, task_uid=task["task_uid"])["ok"])
        anonymous = self.call("GET", "/log", token=admin)["entries"][0]
        self.assertIsNone(anonymous["employee_name"])
        self.assertIsNone(anonymous["employee_id"])
        next_task = self.call("POST", "/tasks", self.task, admin)
        self.call("POST", f"/tasks/{next_task['id']}/confirm", scan, token, task_uid=next_task["task_uid"])
        public = self.call("GET", "/log")["entries"][0]
        self.assertIsNone(public["employee_name"])
        self.assertIsNone(public["employee_id"])
        identified = self.call("GET", "/log", token=admin)["entries"][0]
        self.assertEqual(identified["employee_name"], "Кладовщик")
        self.assertIsInstance(identified["employee_id"], int)

    def test_upgrade_v5_preserves_active_tasks(self):
        old_path = db.DB_PATH.with_name("v5.db")
        with patch.object(db, "DB_PATH", old_path):
            with closing(db.connect()) as con:
                con.executescript(db.SCHEMA)
                con.execute("PRAGMA user_version = 5")
                con.execute("INSERT INTO products(id, sku, name, barcode) VALUES(1, 'MINE', 'Книга', '111')")
                con.execute(
                    "INSERT INTO tasks(type, product_id, qty, to_address, created_at) "
                    "VALUES('place', 1, 3, 'A-1-1', '2026-01-02')"
                )
            db.ensure()
            task = self.call("GET", "/tasks/1")
            self.assertEqual((task["sku"], task["qty"], task["status"]), ("MINE", 3, "new"))
            self.invite(self.bootstrap())


if __name__ == "__main__":
    unittest.main()
