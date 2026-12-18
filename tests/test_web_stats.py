"""Тесты вынесенных счётчиков «Обзора» (/api/stats) и страницы без COUNT.

В эксплуатации 2026-12-17 14:59 SELECT COUNT(*) FROM tch2200_measurement_data
выполнялся ~14 с, а лимит сессии 10 с (max_statement_time) убивал его с
ошибкой 1969 — и это всё происходило прямо в роуте «/», задерживая
отрисовку страницы после входа. Проверяются:

* роут «/» больше не выполняет COUNT(*) — страница готова мгновенно,
  счётчики грузятся браузером асинхронно с /api/stats;
* /api/stats: синхронный роут (пул потоков), таймаут сессии
  web_stats_timeout (по умолчанию 30 с — пользователь), JSON со счётчиками;
* при ошибке БД — 503 с ok=False; без авторизации — 401.

Тесты не требуют MySQL: соединения подменяются заглушками.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import webapp  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

CFG = {"host": "h", "user": "u", "password": "p", "database": "d",
       "charset": "cp1251", "web_db_connect_timeout": "10",
       "web_lock_wait_timeout": "10"}
COUNT_TABLES = {"tch2200_msk_id": 5, "tch2200_measurement_data": 12345,
                "tch2200_item_run": 3400}


# ----------------------------------------------------------- заглушки MySQL
class Store:
    """Общий для всех соединений список выполненных SQL и счётчики."""

    def __init__(self):
        self.all_executed: list[str] = []
        self.counts = dict(COUNT_TABLES)


class FakeCursor:
    def __init__(self, store: Store):
        self.store = store
        self.description = None
        self._rows: list = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.store.all_executed.append(text)
        if text.startswith("SELECT COUNT(*)"):
            table = text.split()[-1]
            if table == "tch2200_measurement_data" and self.store.counts[table] < 0:
                raise webapp.MySQLError("1969 (70100): max_statement_time exceeded")
            self.description = [("COUNT(*)",)]
            self._rows = [(self.store.counts[table],)]
        elif text.startswith("SELECT ID, MSK_NAME"):
            self.description = [("ID",), ("MSK_NAME",), ("Create_Date",),
                                ("Count",), ("SPC_NAME",), ("REF_F",), ("POWER",)]
            self._rows = []
        elif text.startswith("SELECT ID, Type"):
            self.description = [("ID",), ("Type",), ("Program_ID",),
                                ("Message",), ("Date",), ("IP",)]
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, store: Store):
        self._store = store
        self.closed = False

    def cursor(self):
        return FakeCursor(self._store)

    def commit(self):
        pass

    def close(self):
        self.closed = True


def install_fake_db(monkeypatch, store: Store):
    monkeypatch.setattr(webapp.mysql.connector, "connect",
                        lambda **kw: FakeConn(store))
    # вход без БД: аутентификация подменяется, сессия создаётся как обычно
    monkeypatch.setattr(webapp.auth, "authenticate",
                        lambda cfg, u, p: {"ok": True, "username": u,
                                           "role": "Администратор", "is_admin": True})


def login(client: TestClient):
    client.post("/login", data={"username": "Прокофьев", "password": "x",
                                "next": "/"}, follow_redirects=False)


# ------------------------------------------------------------------- роуты
def test_stats_route_is_sync_and_auth_required():
    """/api/stats — синхронный (пул потоков) и требует авторизации."""
    app = webapp.create_app(dict(CFG))
    endpoint = next(r.endpoint for r in app.routes
                    if getattr(r, "path", None) == "/api/stats")
    assert not asyncio.iscoroutinefunction(endpoint), \
        "/api/stats — async с блокирующим MySQL: вешает event loop"
    with TestClient(app) as client:
        assert client.get("/api/stats").status_code == 401


def test_dashboard_page_has_no_count_queries(monkeypatch):
    """Страница «Обзор» рендерится без COUNT(*): с плейсхолдерами и fetch."""
    store = Store()
    install_fake_db(monkeypatch, store)
    app = webapp.create_app(dict(CFG))
    with TestClient(app) as client:
        login(client)
        resp = client.get("/")
    assert resp.status_code == 200
    all_sql = " | ".join(store.all_executed)
    assert "SELECT COUNT(*)" not in all_sql, \
        "«Обзор» выполняет COUNT(*) — страница снова будет висеть после входа"
    # быстрые запросы страницы остались
    assert "SELECT ID, MSK_NAME" in all_sql
    assert "FROM sync_log" in all_sql
    # шаблон: плейсхолдеры «…» и асинхронная загрузка /api/stats
    html = resp.text
    assert 'id="stat-msk"' in html and 'id="stat-measurements"' in html
    assert 'id="stat-runs"' in html and "loadStats" in html
    assert ">…<" in html  # начальное значение карточек — «…»


def test_stats_returns_counts_with_30s_timeout(monkeypatch):
    """/api/stats: счётчики всех трёх таблиц, лимит сессии 30 с (по умолчанию)."""
    store = Store()
    install_fake_db(monkeypatch, store)
    app = webapp.create_app(dict(CFG))  # в CFG нет web_stats_timeout → 30
    with TestClient(app) as client:
        login(client)
        resp = client.get("/api/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["timeout_sec"] == 30
    assert (data["msk"], data["measurements"], data["runs"]) == \
        (COUNT_TABLES["tch2200_msk_id"], COUNT_TABLES["tch2200_measurement_data"],
         COUNT_TABLES["tch2200_item_run"])
    all_sql = " | ".join(store.all_executed)
    assert "SELECT COUNT(*) FROM tch2200_msk_id" in all_sql
    assert "SELECT COUNT(*) FROM tch2200_measurement_data" in all_sql
    assert "SELECT COUNT(*) FROM tch2200_item_run" in all_sql
    # серверный лимит этого соединения — 30 с, а не 10
    assert "max_statement_time = 30" in all_sql
    assert "max_execution_time = 30000" in all_sql


def test_stats_respects_web_stats_timeout_setting(monkeypatch):
    """web_stats_timeout из settings.cfg попадает в SET SESSION."""
    store = Store()
    install_fake_db(monkeypatch, store)
    cfg = dict(CFG, web_stats_timeout="45")
    app = webapp.create_app(cfg)
    with TestClient(app) as client:
        login(client)
        resp = client.get("/api/stats")
    assert resp.status_code == 200 and resp.json()["timeout_sec"] == 45
    assert "max_statement_time = 45" in " | ".join(store.all_executed)


def test_stats_error_returns_503(monkeypatch):
    """Ошибка БД в /api/stats — 503 и ok=False; страница при этом готова."""
    store = Store()
    store.counts["tch2200_measurement_data"] = -1  # < 0 → заглушка бросает ошибку
    install_fake_db(monkeypatch, store)
    app = webapp.create_app(dict(CFG))
    with TestClient(app) as client:
        login(client)
        resp = client.get("/api/stats")
        assert resp.status_code == 503
        assert resp.json()["ok"] is False
        assert "max_statement_time" in resp.json()["error"]
        # страница «Обзор» при этом рендерится независимо
        assert client.get("/").status_code == 200
