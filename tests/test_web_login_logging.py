"""Тесты подробного логирования входа и неблокирующих роутов веб-интерфейса.

В эксплуатации 2026-12-17 после ввода логина/пароля консоль молчала, а
веб-интерфейс замирал целиком. Проверяются:

* «тяжёлые» роуты (БД) — синхронные функции: FastAPI выполняет их в пуле
  потоков, и долгий запрос MySQL не останавливает event loop (раньше
  «вис» весь сервер: страницы, /api/status, вход других пользователей);
* пошаговый лог входа в консоль: попытка → подключение → таблица/колонки
  → поиск пользователя → пароль (без печати самого пароля) → роль → итог;
* серверный лимит длительности SELECT в db_conn() (max_statement_time /
  max_execution_time) — ограничивает даже чтение из MyISAM;
* лог HTTP-запросов: начало + завершение с длительностью и пользователем.

Тесты не требуют MySQL: соединения подменяются заглушками.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth  # noqa: E402
import webapp  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

CFG = {"host": "h", "user": "u", "password": "p", "database": "d",
       "charset": "cp1251", "web_db_connect_timeout": "10",
       "web_lock_wait_timeout": "10"}


# --------------------------------------------------------- event loop
def test_db_routes_are_sync():
    """Роуты с обращением к MySQL — синхронные (не блокируют event loop)."""
    app = webapp.create_app(dict(CFG))
    found = {}
    for route in app.routes:
        path = getattr(route, "path", None)
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            continue
        if path in ("/", "/measurements", "/measurements/export.csv",
                    "/runs", "/log", "/msk/{msk_id}"):
            found[path] = endpoint
        if path == "/login" and "POST" in getattr(route, "methods", set()):
            found["POST /login"] = endpoint
    assert set(found) == {"/", "POST /login", "/measurements",
                          "/measurements/export.csv", "/runs", "/log",
                          "/msk/{msk_id}"}, "не все роуты найдены"
    for path, endpoint in found.items():
        assert not asyncio.iscoroutinefunction(endpoint), \
            f"{path} — async-роут с блокирующим MySQL: вешает весь сервер"


def test_light_routes_stay_async():
    """Роуты без БД остаются async (это не проблема, просто фиксируем)."""
    app = webapp.create_app(dict(CFG))
    by_path = {}
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is not None and getattr(route, "path", None) == "/api/status":
            by_path["/api/status"] = endpoint
    assert asyncio.iscoroutinefunction(by_path["/api/status"])


# ------------------------------------------- серверный лимит SELECT
class _FakeCursor:
    executed: list[str] = []

    def execute(self, sql, params=None):
        _FakeCursor.executed.append(sql)

    def close(self):
        pass


class _FakeConn:
    def cursor(self):
        return _FakeCursor()

    def close(self):
        pass


def test_db_conn_sets_statement_timeouts(monkeypatch):
    """db_conn(): сессии задаются max_statement_time и max_execution_time."""
    monkeypatch.setattr(webapp.mysql.connector, "connect", lambda **kw: _FakeConn())
    _FakeCursor.executed = []
    webapp.APP_CONFIG = dict(CFG)
    with webapp.db_conn():
        pass
    sqls = " | ".join(_FakeCursor.executed)
    # MariaDB: секунды; MySQL: миллисекунды (10 с -> 10000 мс)
    assert "max_statement_time = 10" in sqls
    assert "max_execution_time = 10000" in sqls


# ------------------------------------------------- лог входа (webapp)
def test_login_success_logs_steps(monkeypatch):
    """Успешный вход печатает в консоль попытку, итог и HTTP-строку."""
    monkeypatch.setattr(webapp.auth, "authenticate", lambda cfg, u, p:
                        {"ok": True, "username": u, "role": "Администратор",
                         "is_admin": True})
    app = webapp.create_app(dict(CFG))
    with caplog_cleared() as records:
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.post("/login", data={"username": "Прокофьев",
                                               "password": "x", "next": "/"},
                               follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/"
    text = "\n".join(r.getMessage() for r in records)
    assert "Вход: попытка входа" in text
    assert "Прокофьев" in text
    assert "Вход: OK" in text
    assert "сессия" in text and "redirect → /" in text
    assert "HTTP: POST /login" in text  # лог HTTP-запросов


def test_login_failure_logs_reason(monkeypatch):
    """Неудачный вход: печатается причина отказа."""
    monkeypatch.setattr(webapp.auth, "authenticate", lambda cfg, u, p:
                        {"ok": False, "error": "Неверный логин или пароль"})
    app = webapp.create_app(dict(CFG))
    with caplog_cleared() as records:
        with TestClient(app) as client:
            resp = client.post("/login", data={"username": "x", "password": "y"},
                               follow_redirects=False)
    assert resp.status_code == 302
    assert "/login?error=" in resp.headers["location"]
    text = "\n".join(r.getMessage() for r in records)
    assert "Вход: ОТКАЗ" in text and "Неверный логин или пароль" in text


# ------------------------------------------------- лог входа (auth.py)
class _AuthCursor:
    def __init__(self, conn):
        self._conn = conn
        self.description = None

    def execute(self, sql, params=None):
        self._conn.last_sql = sql
        self._conn.last_params = params
        if sql.startswith("SELECT * FROM"):
            self.description = [("Login",), ("Password",), ("Role",)]

    def fetchall(self):
        if "information_schema.COLUMNS" in self._conn.last_sql:
            table = self._conn.last_params[0]
            cols = {"пользователи": ["ID", "Login", "Password", "Role"],
                    "users_roles_id": ["ID", "Name"]}.get(table, [])
            return [(c,) for c in cols]
        return []

    def fetchone(self):
        sql = self._conn.last_sql
        if sql.startswith("SELECT * FROM"):
            return ("Прокофьев", "secret123", 1)
        if sql.startswith("SELECT `Name`"):
            return ("Администратор",)
        return None

    def close(self):
        pass


class _AuthConn:
    last_sql = ""
    last_params = None

    def cursor(self):
        return _AuthCursor(self)

    def close(self):
        pass


def test_auth_step_logging_ok(monkeypatch, caplog):
    """Пошаговый лог авторизации: подключение, таблица, пароль, роль, итог."""
    monkeypatch.setattr(auth, "_connect", lambda config: _AuthConn())
    with caplog.at_level(logging.INFO, logger="auth"):
        result = auth.authenticate({"host": "h", "user": "u", "password": "p",
                                    "database": "d", "charset": "cp1251"},
                                   "Прокофьев", "secret123")
    assert result["ok"] is True and result["is_admin"] is True
    text = "\n".join(r.getMessage() for r in caplog.records)
    for fragment in ("Авторизация: подключение к MySQL",
                     "таблица 'пользователи'",
                     "логин='Login'", "поиск пользователя",
                     "пароль для 'Прокофьев' совпал (открытый текст)",
                     "роль id=1 → 'Администратор'",
                     "вход разрешён", "итог за"):
        assert fragment in text, f"нет строки лога: {fragment}"


def test_auth_step_logging_bad_password(monkeypatch, caplog):
    """Неверный пароль: причина видна в логе, сам пароль не печатается."""
    monkeypatch.setattr(auth, "_connect", lambda config: _AuthConn())
    with caplog.at_level(logging.INFO, logger="auth"):
        result = auth.authenticate({"host": "h", "user": "u", "password": "p",
                                    "database": "d", "charset": "cp1251"},
                                   "Прокофьев", "wrong")
    assert result["ok"] is False
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "НЕ совпал" in text
    assert "wrong" not in text  # пароль в лог не попадает


# ------------------------------------------------------------- утилиты
def caplog_cleared():
    """Контекст, собирающий записи корневого логгера (вместо fixture caplog
    для использования внутри with TestClient в одном блоке)."""
    import contextlib

    records: list = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Handler(level=0)
    root = logging.getLogger()
    root.addHandler(handler)

    @contextlib.contextmanager
    def ctx():
        old_level = root.level
        root.setLevel(logging.INFO)  # INFO-записи не отсекаются уровнем root
        try:
            yield records
        finally:
            root.setLevel(old_level)
            root.removeHandler(handler)
    return ctx()
