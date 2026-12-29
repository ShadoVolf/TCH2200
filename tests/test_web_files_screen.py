"""Тесты страниц «Файлы» (SetupFileDirectory) и «Камера» (скриншоты).

Проверяется (по образцу страницы «Файлы» JavaSync_New / WebFileTransfer):

* страница «Файлы»: если SetupFileDirectory не задан в настройках —
  сообщение «не настроен»; если задан (settings.cfg) — список файлов,
  фильтр, скачивание только разрешённых расширений, защита от «..» и
  разделителей пути;
* загрузка файлов: только Администратору, только в SetupFileDirectory,
  расширение из белого списка, при совпадении имени — перезапись,
  имя с путём обрезается до имени файла;
* страница «Камера»: рендер без запущенного воркера и с данными
  статуса, /screen/shot.png без скриншота — 404, со скриншотом — PNG.

Тесты не требуют MySQL и не захватывают экран: соединения и воркер
подменяются заглушками.
"""
from __future__ import annotations

import contextlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import webapp  # noqa: E402
from mysql.connector import Error as MySQLError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

CFG = {"host": "h", "user": "u", "password": "p", "database": "d",
       "charset": "cp1251", "port": "3306", "serial": "004",
       "web_db_connect_timeout": "10", "web_lock_wait_timeout": "10",
       "setup_file_directory": ""}

ADMIN = {"username": "admin", "role": "Администратор", "is_admin": True}
OPERATOR = {"username": "op", "role": "Оператор ПСИ", "is_admin": False}


@contextlib.contextmanager
def _no_db(*args, **kwargs):
    """db_conn(), вечно падающий ошибкой MySQL (БД недоступна)."""
    raise MySQLError("нет БД")
    yield  # pragma: no cover


def _client(monkeypatch, session, setup_dir=""):
    monkeypatch.setattr(webapp.auth, "get_session",
                        lambda token: dict(session) if session else None)
    monkeypatch.setattr(webapp, "db_conn", _no_db)
    cfg = dict(CFG)
    if setup_dir:
        cfg["setup_file_directory"] = setup_dir
    app = webapp.create_app(cfg)
    return TestClient(app)


# ------------------------------------------------------------------- страница
def test_files_page_not_configured(monkeypatch):
    """SetupFileDirectory нет в настройках — страница сообщает об этом."""
    with _client(monkeypatch, ADMIN) as c:
        r = c.get("/files")
        assert r.status_code == 200
        assert "не настроен" in r.text
        assert "SetupFileDirectory" in r.text


def test_files_page_lists_files(monkeypatch, tmp_path):
    (tmp_path / "profile.qcc").write_bytes(b"qcc-data")
    (tmp_path / "config.db").write_bytes(b"db-data")
    (tmp_path / "virus.exe").write_bytes(b"no")  # расширение вне списка
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.get("/files")
        assert r.status_code == 200
        assert "profile.qcc" in r.text
        assert "config.db" in r.text
        assert "virus.exe" in r.text
        # .exe нельзя скачать — кнопки нет
        assert 'name=virus.exe"' not in r.text.replace("%20", " ")
        assert 'name=profile.qcc' in r.text.replace("%20", " ")


def test_files_page_filter(monkeypatch, tmp_path):
    (tmp_path / "alpha.set").write_bytes(b"a")
    (tmp_path / "beta.tpr").write_bytes(b"b")
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.get("/files", params={"filter": "alpha"})
        assert r.status_code == 200
        assert "alpha.set" in r.text
        assert "beta.tpr" not in r.text


# ---------------------------------------------------------------- скачивание
def test_files_download_ok(monkeypatch, tmp_path):
    (tmp_path / "prof.qcc").write_bytes(b"qcc-data")
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.get("/files/download", params={"name": "prof.qcc"})
        assert r.status_code == 200
        assert r.content == b"qcc-data"
        assert "attachment" in r.headers.get("content-disposition", "")


def test_files_download_rejects_path_traversal(monkeypatch, tmp_path):
    (tmp_path / "prof.qcc").write_bytes(b"qcc")
    secret = tmp_path.parent / "secret.qcc"
    secret.write_bytes(b"secret")
    try:
        with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
            for bad in ("../secret.qcc", "..\\secret.qcc", "a/b.qcc", "..", ""):
                r = c.get("/files/download", params={"name": bad})
                assert r.status_code in (400, 404), bad
    finally:
        secret.unlink()


def test_files_download_rejects_bad_ext(monkeypatch, tmp_path):
    (tmp_path / "run.exe").write_bytes(b"exe")
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.get("/files/download", params={"name": "run.exe"})
        assert r.status_code == 400
        assert "разреш" in r.text


# ------------------------------------------------------------------ загрузка
def test_files_upload_admin(monkeypatch, tmp_path):
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.post("/files/upload", files={"file": ("new.qcc", b"qcc-123")})
        assert r.status_code == 200 or r.status_code == 302
        assert (tmp_path / "new.qcc").read_bytes() == b"qcc-123"


def test_files_upload_overwrites(monkeypatch, tmp_path):
    (tmp_path / "same.qcc").write_bytes(b"old")
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.post("/files/upload", files={"file": ("same.qcc", b"new")})
        assert r.status_code in (200, 302)
        assert (tmp_path / "same.qcc").read_bytes() == b"new"


def test_files_upload_denied_for_operator(monkeypatch, tmp_path):
    with _client(monkeypatch, OPERATOR, setup_dir=str(tmp_path)) as c:
        r = c.post("/files/upload", files={"file": ("x.qcc", b"x")})
        assert r.status_code == 403
        assert not (tmp_path / "x.qcc").exists()


def test_files_upload_rejects_bad_ext(monkeypatch, tmp_path):
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.post("/files/upload", files={"file": ("evil.bat", b"x")})
        assert r.status_code == 400
        assert not (tmp_path / "evil.bat").exists()


def test_files_upload_strips_path(monkeypatch, tmp_path):
    """Браузерный полный путь C:\\dir\\x.qcc обрезается до имени."""
    with _client(monkeypatch, ADMIN, setup_dir=str(tmp_path)) as c:
        r = c.post("/files/upload",
                   files={"file": ("C:\\dir\\sub\\up.qcc", b"up")})
        assert r.status_code in (200, 302)
        assert (tmp_path / "up.qcc").read_bytes() == b"up"
        assert not (tmp_path / "C:dirsubup.qcc").exists()


# ------------------------------------------------------------------- камера
def test_screen_page_without_worker(monkeypatch):
    with _client(monkeypatch, ADMIN) as c:
        r = c.get("/screen")
        assert r.status_code == 200
        assert "не запущен" in r.text


def test_screen_page_with_worker(monkeypatch):
    class _StubWorker:
        settings = {}

        def status(self):
            return {"alive": True, "running_now": False, "interval_min": 5,
                    "directory": "screenshots/TCH2200", "retention_days": 7,
                    "last_cycle": "22.12.26 10:00:00",
                    "chambers": [{"Camera": "1", "Status": "RUN",
                                  "Set": "-5.00", "Actual": "-4.99",
                                  "SetTemp": -5.0, "ActualTemp": -4.99,
                                  "Alarm": "OK", "DateTime": "22.12.26 10:00:00"}],
                    "has_shot": True, "last_shot_time": "22.12.26 10:00:00",
                    "last_shot_kb": 210, "last_status_note": "отправлено",
                    "last_shot_note": "отправлен (210 КБ)",
                    "last_error": None, "cycle_count": 3}

        def get_last_shot(self):
            return b"\x89PNG\r\n\x1a\nfake"

    monkeypatch.setattr(webapp, "get_screen_worker", lambda: _StubWorker())
    with _client(monkeypatch, ADMIN) as c:
        r = c.get("/screen")
        assert r.status_code == 200
        assert "Работаем" in r.text
        assert "-4.99" in r.text
        assert "/screen/shot.png" in r.text
        # скриншот отдаётся
        png = c.get("/screen/shot.png")
        assert png.status_code == 200
        assert png.content.startswith(b"\x89PNG")
        assert png.headers["content-type"] == "image/png"


def test_screen_shot_404_without_shot(monkeypatch):
    class _StubWorker:
        settings = {}

        def get_last_shot(self):
            return None

    monkeypatch.setattr(webapp, "get_screen_worker", lambda: _StubWorker())
    with _client(monkeypatch, ADMIN) as c:
        r = c.get("/screen/shot.png")
        assert r.status_code == 404


def test_screen_now_requires_admin(monkeypatch):
    with _client(monkeypatch, OPERATOR) as c:
        r = c.post("/screen/now")
        assert r.status_code == 403
