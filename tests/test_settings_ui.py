"""Тесты вкладки «Настройки» и почты «только WARNING/ERROR».

Проверяется:

* почта по умолчанию отправляет только предупреждения и ошибки
  (mail_info_enabled=0): «Новые данные», вход, запуск/остановка не уходят
  в app_log; INFO включается ключом mail_info_enabled=1;
* вкладка «Настройки»: доступ только Администратору, значения папок
  синхронизации из БД и локального зеркала;
* сохранение папок: локально (settings.cfg через save_settings_file) и
  на сервере (save_program_option → program_options_service), применение
  к работающему воркеру (apply_folders);
* настройки подключения к БД: проверка пробным подключением до сохранения
  (при ошибке settings.cfg не меняется), сохранение host/port/user/
  password/database/charset, перезапуск фонового воркера;
* порт MySQL из настроек прокидывается в подключения воркера;
* порядок ключей settings.cfg сохраняется при записи (save_settings_file).

Тесты не требуют MySQL: соединения подменяются заглушками.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sync_service  # noqa: E402
import webapp  # noqa: E402
from config_loader import DEFAULT_CONFIG, save_settings_file  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from mail_logger import MailConfig, MailLogger, mail_config_from_settings  # noqa: E402
from mysql.connector import Error as MySQLError  # noqa: E402

CFG = {"host": "h", "user": "u", "password": "p", "database": "d",
       "charset": "cp1251", "port": "3306", "serial": "004",
       "web_db_connect_timeout": "10", "web_lock_wait_timeout": "10"}

ADMIN = {"username": "admin", "role": "Администратор", "is_admin": True}
OPERATOR = {"username": "op", "role": "Оператор ПСИ", "is_admin": False}


# ------------------------------------------------------------- утилиты
def _client(monkeypatch, session):
    """TestClient с подменённой сессией (без реального входа/БД)."""
    monkeypatch.setattr(webapp.auth, "get_session",
                        lambda token: dict(session) if session else None)
    app = webapp.create_app(dict(CFG))
    return TestClient(app)


@contextlib.contextmanager
def _no_db(*args, **kwargs):
    """db_conn(), вечно падающий ошибкой MySQL (БД недоступна)."""
    raise MySQLError("нет БД")
    yield  # pragma: no cover


@contextlib.contextmanager
def _fake_db():
    yield object()  # соединение-заглушка (запросы не выполняются)


# ================================================== почта: только WARNING/ERROR
def test_mail_info_suppressed_by_default():
    """По умолчанию почта — только предупреждения и ошибки (без INFO)."""
    mail = MailLogger(MailConfig(enabled=True, info_enabled=False))
    assert mail.info("Вход в веб-интерфейс") is False
    assert mail.info("Запуск синхронизации") is False
    assert mail.notify_new_data("Добавлено: measurements: 5", "таблица") is False
    assert mail._queue.qsize() == 0
    assert mail.warning("Файлы заняты ПО станка") is True
    assert mail.error("Ошибка цикла синхронизации") is True
    assert mail._queue.qsize() == 2


def test_mail_info_enabled_by_key():
    """INFO-письма включаются mail_info_enabled=1."""
    mail = MailLogger(MailConfig(enabled=True, info_enabled=True))
    assert mail.info("Новые данные") is True
    assert mail.notify_new_data("Добавлено: measurements: 5") is True
    assert mail.stats()["info_enabled"] is True


def test_mail_config_from_settings_info_flag():
    """Ключ mail_info_enabled читается из настроек (по умолчанию 0)."""
    cfg = mail_config_from_settings({"mail_enabled": "1"})
    assert cfg.info_enabled is False
    cfg2 = mail_config_from_settings({"mail_enabled": "1", "mail_info_enabled": "1"})
    assert cfg2.info_enabled is True


# ================================================== конфиг: новые ключи
def test_default_config_has_new_keys():
    assert DEFAULT_CONFIG["port"] == "3306"
    assert DEFAULT_CONFIG["mail_info_enabled"] == "0"
    assert "run_file_directory" in DEFAULT_CONFIG
    assert "options_file_directory" in DEFAULT_CONFIG


def test_save_settings_file_updates_and_appends(tmp_path):
    """Запись настроек: существующий ключ обновляется, новый добавляется,
    порядок строк и комментарии сохраняются."""
    f = tmp_path / "settings.cfg"
    f.write_text("host=old\nuser=u\n# комментарий\nSERIAL=004\n",
                 encoding="utf-8")
    assert save_settings_file(str(f), {"host": "new", "serial": "005"}) is True
    text = f.read_text(encoding="utf-8")
    assert "host=new" in text
    assert "host=old" not in text
    assert "user=u" in text          # нетронутые ключи сохраняются
    assert "# комментарий" in text   # комментарии сохраняются
    assert "SERIAL=004" in text      # другой ключ с похожим именем цел
    assert "serial=005" in text      # новый ключ добавлен


# ============================== сохранение параметров в program_options_service
class _OptCursor:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=None):
        self._conn.sqls.append(sql)

    def fetchone(self):
        sql = self._conn.sqls[-1]
        if "program_options_parameters" in sql:
            return (11,) if self._conn.param_exists else None
        if "program_options_service" in sql:
            return ("старое",) if self._conn.service_row else None
        return None

    def close(self):
        pass


class _OptConn:
    def __init__(self, param_exists=True, service_row=False):
        self.param_exists = param_exists
        self.service_row = service_row
        self.sqls: list[str] = []
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return _OptCursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def test_save_program_option_inserts_when_missing():
    from config_loader import save_program_option
    conn = _OptConn(param_exists=True, service_row=False)
    assert save_program_option(conn, 7, "RunFileDirectory", "E:\\новая") is True
    assert any("INSERT INTO program_options_service" in s for s in conn.sqls)
    assert conn.committed is True


def test_save_program_option_updates_existing():
    from config_loader import save_program_option
    conn = _OptConn(param_exists=True, service_row=True)
    assert save_program_option(conn, 7, "RunFileDirectory", "E:\\новая") is True
    assert any("UPDATE program_options_service" in s for s in conn.sqls)
    assert not any("INSERT INTO program_options_service" in s for s in conn.sqls)


def test_save_program_option_unknown_param():
    from config_loader import save_program_option
    conn = _OptConn(param_exists=False)
    assert save_program_option(conn, 7, "НетТакого", "x") is False
    assert conn.committed is False


# ================================================== воркер: порт и папки
def test_worker_connect_includes_port(monkeypatch):
    """Порт из настроек передаётся в подключение MySQL воркера."""
    captured = {}

    def fake_connect(**kw):
        captured.update(kw)
        return object()

    monkeypatch.setattr(sync_service.mysql.connector, "connect", fake_connect)
    monkeypatch.setattr(sync_service.sql_logging, "wrap_connection", lambda c: c)
    worker = sync_service.SyncWorker({"host": "h", "user": "u", "password": "p",
                                      "database": "d", "charset": "cp1251",
                                      "port": "3307"})
    assert worker._connect() is True
    assert captured.get("port") == 3307


def test_worker_connect_default_port(monkeypatch):
    captured = {}

    def fake_connect(**kw):
        captured.update(kw)
        return object()

    monkeypatch.setattr(sync_service.mysql.connector, "connect", fake_connect)
    monkeypatch.setattr(sync_service.sql_logging, "wrap_connection", lambda c: c)
    worker = sync_service.SyncWorker({"host": "h", "user": "u", "password": "p",
                                      "database": "d", "charset": "cp1251"})
    assert worker._connect() is True
    assert "port" not in captured  # без ключа — стандартный порт MySQL


def test_worker_apply_folders():
    worker = sync_service.SyncWorker({"serial": "004"})
    worker.settings = {"RunFileDirectory": "E:\\старая", "OptionsFileDirectory": "E:\\старая\\opt"}
    worker.apply_folders("D:\\новая", "D:\\новая\\opt")
    assert worker.settings["RunFileDirectory"] == "D:\\новая"
    assert worker.settings["OptionsFileDirectory"] == "D:\\новая\\opt"


class _SetupCursor:
    def execute(self, sql, params=None):
        pass

    def fetchone(self):
        return (3,)

    def close(self):
        pass


class _SetupConn:
    def cursor(self):
        return _SetupCursor()


def _make_worker_with_setup(monkeypatch, settings_from_db, config):
    """Воркер с подменённым _setup-окружением (настройки БД, машина, IP)."""

    def fake_load_settings(conn, serial):
        return dict(settings_from_db)

    monkeypatch.setattr(sync_service, "load_settings", fake_load_settings)
    monkeypatch.setattr(sync_service, "get_machine_id_by_serial", lambda c, s: 1)
    monkeypatch.setattr(sync_service, "get_machine_ip_by_serial", lambda c, s: "10.0.0.9")
    worker = sync_service.SyncWorker(config)
    worker.mysql_conn = _SetupConn()
    assert worker._setup() is True
    return worker


def test_worker_setup_folder_fallback_chain(monkeypatch):
    """Папка данных: БД → локальное зеркало (run_file_directory) → data_path."""
    # 1) значение из БД выигрывает
    w = _make_worker_with_setup(monkeypatch,
                                {"RunFileDirectory": "E:\\из_БД", "_options_id": 5, "_ip": "10.0.0.5"},
                                {"serial": "004", "run_file_directory": "D:\\зеркало"})
    assert w.settings["RunFileDirectory"] == "E:\\из_БД"
    # 2) нет в БД — локальное зеркало
    w2 = _make_worker_with_setup(monkeypatch,
                                 {"_options_id": 5, "_ip": "10.0.0.5"},
                                 {"serial": "004", "run_file_directory": "D:\\зеркало"})
    assert w2.settings["RunFileDirectory"] == "D:\\зеркало"
    # 3) нет ни там, ни там — data_path, затем значение по умолчанию
    w3 = _make_worker_with_setup(monkeypatch,
                                 {"_options_id": 5, "_ip": "10.0.0.5"},
                                 {"serial": "004", "data_path": "C:\\наследие"})
    assert w3.settings["RunFileDirectory"] == "C:\\наследие"
    w4 = _make_worker_with_setup(monkeypatch,
                                 {"_options_id": 5, "_ip": "10.0.0.5"},
                                 {"serial": "004"})
    assert w4.settings["RunFileDirectory"] == "E:\\ТЧХ2200"


def test_worker_setup_options_directory_fallback(monkeypatch):
    """Папка конфигурации: из БД, иначе локальное зеркало."""
    w = _make_worker_with_setup(monkeypatch,
                                {"OptionsFileDirectory": "E:\\opt_БД",
                                 "_options_id": 5, "_ip": "10.0.0.5"},
                                {"serial": "004", "options_file_directory": "D:\\opt"})
    assert w.settings["OptionsFileDirectory"] == "E:\\opt_БД"
    w2 = _make_worker_with_setup(monkeypatch,
                                 {"_options_id": 5, "_ip": "10.0.0.5"},
                                 {"serial": "004", "options_file_directory": "D:\\opt"})
    assert w2.settings["OptionsFileDirectory"] == "D:\\opt"


# ================================================== вкладка «Настройки» (web)
def test_settings_routes_are_sync():
    """Роуты настроек обращаются к MySQL — синхронные (пул потоков)."""
    app = webapp.create_app(dict(CFG))
    found = 0
    for route in app.routes:
        path = getattr(route, "path", None)
        if path in ("/settings", "/settings/folders", "/settings/db"):
            found += 1
            assert not asyncio.iscoroutinefunction(route.endpoint), \
                f"{path} — async-роут с блокирующим MySQL: вешает весь сервер"
    assert found == 3, "роуты вкладки «Настройки» не найдены"


def test_settings_page_requires_login(monkeypatch):
    monkeypatch.setattr(webapp.auth, "get_session", lambda token: None)
    app = webapp.create_app(dict(CFG))
    with TestClient(app) as client:
        r = client.get("/settings", follow_redirects=False)
    assert r.status_code == 302
    assert "/login" in r.headers["location"]


def test_settings_page_operator_redirected(monkeypatch):
    """Оператор ПСИ не видит настройки — редирект на «Обзор»."""
    client = _client(monkeypatch, OPERATOR)
    r = client.get("/settings", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/"


def test_settings_page_admin(monkeypatch):
    """Администратору показываются обе секции и текущие значения."""
    monkeypatch.setattr(webapp, "db_conn", _no_db)
    client = _client(monkeypatch, ADMIN)
    r = client.get("/settings")
    assert r.status_code == 200
    assert "Папки синхронизации" in r.text
    assert "RunFileDirectory" in r.text
    assert "OptionsFileDirectory" in r.text
    assert "Подключение к MySQL" in r.text
    assert 'name="save_to_db"' in r.text          # галка «сохранить и в БД»
    assert 'value="h"' in r.text                  # параметры подключения из cfg


def test_folders_post_local_only(monkeypatch):
    """Сохранение папок без галки «в БД»: только settings.cfg + применение."""
    saved = []
    monkeypatch.setattr(webapp, "save_settings_file",
                        lambda f, updates: saved.append(dict(updates)) or True)
    monkeypatch.setattr(webapp, "db_conn", _no_db)  # БД не должна использоваться
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/folders",
                    data={"run_file_directory": "D:\\данные",
                          "options_file_directory": "D:\\конфиг"},
                    follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/settings?saved=folders"
    assert saved == [{"run_file_directory": "D:\\данные",
                      "options_file_directory": "D:\\конфиг"}]
    assert webapp.APP_CONFIG["run_file_directory"] == "D:\\данные"


def test_folders_post_empty_run_dir_rejected(monkeypatch):
    monkeypatch.setattr(webapp, "save_settings_file",
                        lambda f, updates: True)
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/folders", data={"run_file_directory": ""},
                    follow_redirects=False)
    assert r.status_code == 302
    assert "error=" in r.headers["location"]


def test_folders_post_saves_to_db(monkeypatch):
    """С галкой «в БД» параметры пишутся в program_options_service."""
    saved_opts = []
    monkeypatch.setattr(webapp, "db_conn", _fake_db)
    monkeypatch.setattr(webapp, "get_program_options_id", lambda c, s, ip: 7)
    monkeypatch.setattr(webapp, "save_program_option",
                        lambda conn, oid, name, value: saved_opts.append((oid, name, value)) or True)
    monkeypatch.setattr(webapp, "save_settings_file", lambda f, u: True)
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/folders",
                    data={"run_file_directory": "D:\\данные",
                          "options_file_directory": "",
                          "save_to_db": "1"},
                    follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/settings?saved=folders"
    # пустая папка конфигурации не сохраняется; папка данных — в БД
    assert saved_opts == [(7, "RunFileDirectory", "D:\\данные")]


# ============================== настройки подключения к БД (пробное подключение)
class _OkConn:
    def close(self):
        pass


def test_db_post_saves_after_test_connect(monkeypatch, tmp_path):
    """Успешная проверка → settings.cfg перезаписан, APP_CONFIG обновлён."""
    cfg_file = tmp_path / "settings.cfg"
    cfg_file.write_text("host=old\nuser=old_user\n", encoding="utf-8")
    monkeypatch.setattr(webapp.mysql.connector, "connect", lambda **kw: _OkConn())
    monkeypatch.setattr(webapp, "_settings_file", str(cfg_file))
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/db",
                    data={"host": "новый_хост", "port": "3307", "user": "u2",
                          "password": "", "database": "d2", "charset": "utf8"},
                    follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/settings?saved=db"
    text = cfg_file.read_text(encoding="utf-8")
    assert "host=новый_хост" in text
    assert "port=3307" in text
    assert "user=u2" in text
    assert "database=d2" in text
    assert "charset=utf8" in text
    assert "password=p" in text          # пустое поле = прежний пароль
    assert "user=old_user" not in text    # старые значения заменены
    assert webapp.APP_CONFIG["host"] == "новый_хост"
    assert webapp.APP_CONFIG["port"] == "3307"


def test_db_post_bad_connection_not_saved(monkeypatch, tmp_path):
    """Пробное подключение не удалось — settings.cfg не меняется."""
    cfg_file = tmp_path / "settings.cfg"
    cfg_file.write_text("host=old\n", encoding="utf-8")

    def boom(**kw):
        raise MySQLError("отказано в доступе")

    monkeypatch.setattr(webapp.mysql.connector, "connect", boom)
    monkeypatch.setattr(webapp, "_settings_file", str(cfg_file))
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/db",
                    data={"host": "плохой", "port": "3306", "user": "u",
                          "password": "x", "database": "d"},
                    follow_redirects=False)
    assert r.status_code == 302
    from urllib.parse import unquote
    location = unquote(r.headers["location"])
    assert "error=" in location
    assert "не сохранены" in location
    assert cfg_file.read_text(encoding="utf-8") == "host=old\n"
    assert webapp.APP_CONFIG["host"] == "h"  # конфиг приложения не тронут


def test_db_post_bad_port_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(webapp.mysql.connector, "connect", lambda **kw: _OkConn())
    cfg_file = tmp_path / "settings.cfg"
    cfg_file.write_text("host=old\n", encoding="utf-8")
    monkeypatch.setattr(webapp, "_settings_file", str(cfg_file))
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/db",
                    data={"host": "h2", "port": "абракадабра", "user": "u",
                          "password": "x", "database": "d"},
                    follow_redirects=False)
    assert r.status_code == 302
    assert "error=" in r.headers["location"]
    assert cfg_file.read_text(encoding="utf-8") == "host=old\n"


def test_db_post_requires_admin(monkeypatch, tmp_path):
    """Оператор не может менять параметры подключения (403)."""
    monkeypatch.setattr(webapp.mysql.connector, "connect", lambda **kw: _OkConn())
    monkeypatch.setattr(webapp, "_settings_file", str(tmp_path / "s.cfg"))
    client = _client(monkeypatch, OPERATOR)
    r = client.post("/settings/db",
                    data={"host": "h2", "port": "3306", "user": "u",
                          "password": "x", "database": "d"})
    assert r.status_code == 403


def test_db_post_restarts_worker(monkeypatch, tmp_path):
    """После сохранения параметров БД фоновый воркер перезапускается."""

    class _FakeWorker:
        def __init__(self):
            self._alive = True
            self.stopped = False

        def is_alive(self):
            return self._alive

        def stop(self):
            self.stopped = True
            self._alive = False

        def join(self, timeout=None):
            pass

        def start(self):
            pass

    old_w, new_w = _FakeWorker(), _FakeWorker()
    monkeypatch.setattr(webapp, "_worker", old_w)
    monkeypatch.setattr(webapp, "build_worker", lambda f: new_w)
    monkeypatch.setattr(webapp.mysql.connector, "connect", lambda **kw: _OkConn())
    monkeypatch.setattr(webapp, "_settings_file", str(tmp_path / "s.cfg"))
    client = _client(monkeypatch, ADMIN)
    r = client.post("/settings/db",
                    data={"host": "h2", "port": "3306", "user": "u",
                          "password": "p", "database": "d"},
                    follow_redirects=False)
    assert r.status_code == 302
    assert old_w.stopped is True
    assert webapp._worker is new_w
