"""Тесты защиты веб-интерфейса от «вечного» ожидания MySQL.

Причины зависания «Обзора» после входа (наблюдалось в эксплуатации
2026-12-17): таблицы данных MyISAM полностью блокируются на время
импорта/ALTER, и SELECT COUNT(*) дашборда стоит в очереди неограниченно.
Проверяются: движок InnoDB в DDL таблиц данных, ограничение ожидания
блокировок и таймаут подключения в db_conn(), инструмент конвертации.
Тесты не требуют MySQL: коннектор подменяется заглушкой.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import To_msql  # noqa: E402
import webapp  # noqa: E402
from tools import convert_to_innodb  # noqa: E402


# ----------------------------------------------------------------- InnoDB
def test_data_tables_created_as_innodb():
    """DDL таблиц данных в To_msql.py должен использовать InnoDB.

    MyISAM блокирует таблицу целиком на время INSERT/ALTER — на «Обзоре»
    при импорте крутится бесконечная загрузка.
    """
    src = Path(To_msql.__file__).read_text(encoding="utf-8")
    assert "ENGINE=MyISAM" not in src, \
        "в To_msql.py остались MyISAM-таблицы — импорт блокирует чтение"
    assert src.count("ENGINE=InnoDB") >= 6


# ------------------------------------------------------------- db_conn()
def test_db_conn_sets_timeouts(monkeypatch):
    """db_conn(): connection_timeout и session lock_wait_timeout."""
    captured = {}

    class FakeCursor:
        def __init__(self):
            self.executed = []

        def execute(self, sql, params=None):
            self.executed.append(sql)

        def close(self):
            pass

    class FakeConn:
        def __init__(self):
            self.cursor_obj = FakeCursor()
            self.closed = False

        def cursor(self):
            return self.cursor_obj

        def close(self):
            self.closed = True

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return FakeConn()

    monkeypatch.setattr(webapp.mysql.connector, "connect", fake_connect)
    webapp.APP_CONFIG = {"host": "h", "user": "u", "password": "p",
                         "database": "d", "charset": "cp1251",
                         "web_db_connect_timeout": "7",
                         "web_lock_wait_timeout": "5"}
    with webapp.db_conn() as conn:
        assert conn is not None
    assert captured["connection_timeout"] == 7
    sqls = " | ".join(conn.cursor_obj.executed)
    assert "lock_wait_timeout = 5" in sqls
    assert "innodb_lock_wait_timeout = 5" in sqls
    assert conn.closed  # соединение закрыто после запроса


def test_db_conn_defaults_and_bad_settings(monkeypatch):
    """Без настроек — разумные значения по умолчанию; мусор в cfg игнорируется."""
    captured = {}

    class FakeCursor:
        executed: list[str] = []

        def execute(self, sql, params=None):
            FakeCursor.executed.append(sql)

        def close(self):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return FakeConn()

    monkeypatch.setattr(webapp.mysql.connector, "connect", fake_connect)
    webapp.APP_CONFIG = {"host": "h", "user": "u", "password": "p",
                         "database": "d", "charset": "cp1251",
                         "web_db_connect_timeout": "abc",
                         "web_lock_wait_timeout": "99999"}
    with webapp.db_conn():
        pass
    assert captured["connection_timeout"] == 10  # default при «abc»
    assert "lock_wait_timeout = 3600" in " | ".join(FakeCursor.executed)  # clamp 3600


# ------------------------------------------------- convert_to_innodb.py
def test_convert_tool_alters_only_myisam(monkeypatch, capsys):
    """Инструмент конвертации: ALTER только для таблиц не в InnoDB."""
    executed = []

    class FakeCursor:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=None):
            executed.append((sql, params))
            self._conn.last_sql = sql
            self._conn.last_params = params

        def fetchall(self):
            return [(t,) for t in ("tch2200_msk_id", "sync_log", "users")]

        def fetchone(self):
            sql = self._conn.last_sql or ""
            if "information_schema" in sql:
                table = self._conn.last_params[1] if self._conn.last_params else ""
                engine = "InnoDB" if table == "tch2200_msk_id" else "MyISAM"
                return (engine,)
            return None

        def close(self):
            pass

    class FakeConn:
        last_sql = None
        last_params = None

        def cursor(self):
            return FakeCursor(self)

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(convert_to_innodb.mysql.connector, "connect",
                        lambda **kw: FakeConn())
    config = {"host": "h", "user": "u", "password": "p", "database": "coordinator",
              "charset": "cp1251"}
    changed = convert_to_innodb.convert(config, apply=True)
    out = capsys.readouterr().out
    assert changed == 1
    alters = [s for s, _ in executed if s.startswith("ALTER TABLE")]
    assert alters == ["ALTER TABLE sync_log ENGINE=InnoDB"]
    assert "уже InnoDB" in out
    assert "users" not in out  # таблицы не из списка TCH2200 не трогаются


# ---------------------------------------- автоконвертация при старте
def test_auto_convert_myisam_to_innodb(monkeypatch, caplog):
    """convert_myisam_to_innodb(): ALTER только для таблиц не в InnoDB.

    CREATE TABLE IF NOT EXISTS не трогает существующие таблицы, поэтому у
    баз старой версии они остаются в MyISAM и блокируют «Обзор». Функция
    вызывается при старте и конвертирует их автоматически.
    """
    engines = {"tch2200_msk_id": "InnoDB", "tch2200_item_run": "MyISAM",
               "tch2200_measurement_data": "myisam", "sync_log": None,
               "files": "Aria", "saunders": "InnoDB"}
    executed = []

    class FakeCursor:
        def execute(self, sql, params=None):
            executed.append((sql, params))

        def fetchone(self):
            sql, params = executed[-1]
            if "information_schema" in sql:
                engine = engines.get(params[0])
                return (engine,) if engine else None
            return None

        def close(self):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

        def close(self):
            pass

    conn = FakeConn()
    with caplog.at_level(logging.INFO, logger="To_msql"):
        changed = To_msql.convert_myisam_to_innodb(conn)
    alters = [s for s, _ in executed if s.startswith("ALTER TABLE")]
    assert alters == ["ALTER TABLE `tch2200_item_run` ENGINE=InnoDB",
                      "ALTER TABLE `tch2200_measurement_data` ENGINE=InnoDB",
                      "ALTER TABLE `files` ENGINE=InnoDB"]
    assert changed == 3
    # отсутствие таблицы (sync_log: None) не вызывает ALTER и не падает
    assert not any("`sync_log`" in s for s, _ in executed)
    text = "\n".join(r.message for r in caplog.records)
    assert "tch2200_item_run" in text  # в логе видно, что конвертируется


def test_create_tables_runs_auto_convert(monkeypatch):
    """create_mysql_tables_if_not_exist вызывает автоконвертацию при старте."""
    calls = []

    class FakeCursor:
        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return None

        def close(self):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

    monkeypatch.setattr(To_msql, "convert_myisam_to_innodb",
                        lambda conn: calls.append(conn) or 0)
    conn = FakeConn()
    To_msql.create_mysql_tables_if_not_exist(conn)
    assert calls == [conn]  # функция вызвана один раз с переданным conn
