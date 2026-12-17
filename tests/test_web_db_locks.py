"""Тесты защиты веб-интерфейса от «вечного» ожидания MySQL.

Причины зависания «Обзора» после входа (наблюдалось в эксплуатации
2026-12-17): таблицы данных MyISAM полностью блокируются на время
импорта/ALTER, и SELECT COUNT(*) дашборда стоит в очереди неограниченно.
Проверяются: движок MyISAM в DDL без автоконвертации, ограничение ожидания
блокировок и таймаут подключения в db_conn().
Тесты не требуют MySQL: коннектор подменяется заглушкой.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import To_msql  # noqa: E402
import webapp  # noqa: E402


# ------------------------------------------------------------------ MyISAM
def test_data_tables_created_as_myisam():
    """DDL таблиц данных в To_msql.py должен использовать MyISAM.

    Решение эксплуатации (2026-12-17): конвертация в InnoDB отменена,
    таблицы остаются в MyISAM (как в исходной версии).
    """
    src = Path(To_msql.__file__).read_text(encoding="utf-8")
    assert "ENGINE=InnoDB" not in src, \
        "в To_msql.py есть InnoDB-таблицы — конвертация отменена"
    assert src.count("ENGINE=MyISAM") >= 6


def test_create_tables_no_engine_conversion():
    """create_mysql_tables_if_not_exist не конвертирует движки при старте.

    Автоконвертация MyISAM→InnoDB (ALTER TABLE … ENGINE=InnoDB) копирует
    таблицу целиком под монопольной блокировкой и «вешает» «Обзор» на всё
    время копирования — при старте допускаются только CREATE TABLE и
    ALTER TABLE ADD COLUMN.
    """
    executed = []

    class FakeCursor:
        def execute(self, sql, params=None):
            executed.append(sql)

        def fetchone(self):
            return None  # все колонки «отсутствуют» → разрешённые ALTER ADD COLUMN

        def close(self):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

    To_msql.create_mysql_tables_if_not_exist(FakeConn())
    engine_alters = [s for s in executed
                     if s.lstrip().startswith("ALTER TABLE") and "ENGINE=" in s]
    assert engine_alters == [], \
        "при старте выполняется конвертация движка — «Обзор» зависнет на её время"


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
