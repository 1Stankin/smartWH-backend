"""Учётные записи, сеансы и одноразовые коды регистрации сотрудников."""
from __future__ import annotations

import base64
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from io import BytesIO
from threading import BoundedSemaphore
from typing import Annotated, Literal

import segno
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

import db
from errors import ApiError

router = APIRouter(tags=["Сотрудники"])
SESSION_SECONDS = 12 * 60 * 60
CODE_SECONDS = 24 * 60 * 60
password_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
# Ограничить пиковую память, когда несколько запросов проверяют пароль одновременно.
password_slots = BoundedSemaphore(4)
dummy_hash = password_hasher.hash(secrets.token_urlsafe(32))

Login = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Authorization = Annotated[str | None, Header()]


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login: Login
    password: str = Field(min_length=1, max_length=256, repr=False)


class AccountBody(LoginBody):
    name: Name
    password: str = Field(min_length=10, max_length=256, repr=False)


class RegisterBody(AccountBody):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class Session(BaseModel):
    token: str
    login: str
    expires_at: str
    role: Literal["admin", "employee"]
    name: str


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def create_user(con: sqlite3.Connection, body: AccountBody, role: str) -> int:
    with password_slots:
        password_hash = password_hasher.hash(body.password)
    result = con.execute(
        """INSERT INTO users(login, name, password_hash, role) VALUES(?, ?, ?, ?)
           ON CONFLICT(login) DO NOTHING""",
        (body.login.casefold(), body.name, password_hash, role),
    )
    if not result.rowcount:
        raise ApiError(409, "login_taken", "Этот логин уже занят")
    return result.lastrowid


def create_admin(login: str, name: str, password: str) -> None:
    body = AccountBody(login=login, name=name, password=password)
    with closing(db.connect()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
            raise ApiError(409, "admin_exists", "Первый администратор уже создан")
        create_user(con, body, "admin")


def new_session(con: sqlite3.Connection, user_id: int, role: str, name: str, login: str) -> Session:
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    con.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    con.execute(
        "INSERT INTO sessions(token_hash, user_id, expires_at) VALUES(?, ?, ?)",
        (digest(token), user_id, now + SESSION_SECONDS),
    )
    return Session(
        token=token, role=role, name=name, login=login,
        expires_at=datetime.fromtimestamp(now + SESSION_SECONDS, UTC).isoformat(),
    )


def session_user(authorization: Authorization = None) -> sqlite3.Row | None:
    if authorization is None:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token:
        with closing(db.connect()) as con:
            row = con.execute(
                """SELECT u.id, u.role, s.token_hash FROM users u
                   JOIN sessions s ON s.user_id = u.id
                   WHERE s.token_hash = ? AND s.expires_at > ?""",
                (digest(token), int(time.time())),
            ).fetchone()
        if row:
            return row
    raise ApiError(401, "invalid_session", "Сеанс завершён. Войдите снова")


def require_admin(user: sqlite3.Row | None) -> sqlite3.Row:
    if user is None:
        raise ApiError(401, "login_required", "Войдите под учётной записью администратора")
    if user["role"] != "admin":
        raise ApiError(403, "admin_required", "Операция доступна только администратору")
    return user


def warehouse_admin(user=Depends(session_user)) -> None:
    """До настройки первого администратора доступен прежний деморежим."""
    if user is None:
        with closing(db.connect()) as con:
            if not con.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
                return
    require_admin(user)


@router.post("/auth/login")
def login(body: LoginBody, response: Response) -> Session:
    with closing(db.connect()) as con, con:
        row = con.execute(
            "SELECT id, name, role, login, password_hash FROM users WHERE login=?",
            (body.login.casefold(),),
        ).fetchone()
        try:
            with password_slots:
                password_hasher.verify(row["password_hash"] if row else dummy_hash, body.password)
        except VerifyMismatchError:
            raise ApiError(401, "invalid_credentials", "Неверный логин или пароль") from None
        if row is None:
            raise ApiError(401, "invalid_credentials", "Неверный логин или пароль")
        con.execute("BEGIN IMMEDIATE")
        response.headers["Cache-Control"] = "no-store"
        return new_session(con, row["id"], row["role"], row["name"], row["login"])


@router.post("/auth/logout")
def logout(user=Depends(session_user)):
    if user is None:
        raise ApiError(401, "login_required", "Войдите в учётную запись")
    with closing(db.connect()) as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (user["token_hash"],))
    return {"ok": True}


class Employee(BaseModel):
    name: str
    login: str


class EmployeeDirectory(BaseModel):
    employees: list[Employee]


@router.get("/employees")
def list_employees(response: Response, user=Depends(session_user)) -> EmployeeDirectory:
    require_admin(user)
    with closing(db.connect()) as con:
        rows = con.execute(
            "SELECT name, login FROM users WHERE role='employee' ORDER BY name, login"
        )
        employees = [Employee(name=row["name"], login=row["login"]) for row in rows]
    response.headers["Cache-Control"] = "no-store"
    return EmployeeDirectory(employees=employees)


class EmployeeInvitation(BaseModel):
    code: str
    expires_at: str
    qr_png_base64: str


def invitation_qr(code: str) -> str:
    qr = segno.make_qr(f"smartwh:invite:v1:{code}", mode="byte", error="M", boost_error=False)
    png = BytesIO()
    qr.save(png, kind="png", scale=8, border=4, dark="black", light="white")
    return base64.b64encode(png.getvalue()).decode("ascii")


@router.post("/employees/invitations", status_code=201)
def issue_code(response: Response, user=Depends(session_user)) -> EmployeeInvitation:
    admin = require_admin(user)
    now = int(time.time())
    expires = now + CODE_SECONDS
    code = secrets.token_hex(6).upper()
    invitation = EmployeeInvitation(
        code=code, expires_at=datetime.fromtimestamp(expires, UTC).isoformat(),
        qr_png_base64=invitation_qr(code),
    )
    with closing(db.connect()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM employee_invitations WHERE expires_at <= ?", (now,))
        con.execute(
            "INSERT INTO employee_invitations(code_hash, created_by, expires_at) VALUES(?, ?, ?)",
            (digest(code), admin["id"], expires),
        )
    response.headers["Cache-Control"] = "no-store"
    return invitation


@router.post("/auth/register", status_code=201)
def register(body: RegisterBody, response: Response) -> Session:
    code = body.code.replace(" ", "").upper()
    with closing(db.connect()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        consumed = con.execute(
            "DELETE FROM employee_invitations WHERE code_hash=? AND expires_at > ?",
            (digest(code), int(time.time())),
        )
        if not consumed.rowcount:
            raise ApiError(400, "invalid_code", "Код регистрации недействителен или уже использован")
        user_id = create_user(con, body, "employee")
        response.headers["Cache-Control"] = "no-store"
        return new_session(con, user_id, "employee", body.name, body.login.casefold())
