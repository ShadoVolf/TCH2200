"""Тесты SQL-логирования (sql_logging.py).

Каждый SQL-запрос пишется в журнал до выполнения: зависший запрос виден
как строка «SQL: …» без завершения. Проверяются: формат строки (ужимание
пробелов, обрезка длины, executemany с числом строк), порядок «лог →
выполнение», делегирование методов обёртками соединения/курсора и
выключение через set_enabled(False).
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sql_logging  # noqa: E402


def test_log_sql_compacts_and_truncates(caplog):
    """Текст запроса в одну строку, параметры и обрезка длины."""
    with caplog.at_level(logging.INFO, logger="sql"):
        sql_logging.log_sql("SELECT *\n  FROM  tch2200_msk_id\n WHERE ID = %s", ("x",))
    text = caplog.records[-1].getMessage()
    assert text == "SQL: SELECT * FROM tch2200_msk_id WHERE ID = %s | параметры: ('x',)"

    with caplog.at_level(logging.INFO, logger="sql"):
        sql_logging.log_sql("SELECT " + "A" * 1000)
    text = caplog.records[-1].getMessage()
    assert len(text) == len("SQL: ") + sql_logging.MAX_SQL_LEN
    assert text.endswith("…")

    with caplog.at_level(logging.INFO, logger="sql"):
        sql_logging.log_sql("SELECT 1", None)  # без параметров — без слова «параметры»
    assert "параметры" not in caplog.records[-1].getMessage()


def test_log_sql_executemany_counts_rows(caplog):
    """executemany: печатается число строк, а не сами значения."""
    with caplog.at_level(logging.INFO, logger="sql"):
        sql_logging.log_sql("INSERT IGNORE INTO t (a) VALUES (%s)", None, many=1000)
    text = caplog.records[-1].getMessage()
    assert "executemany × 1000 строк" in text
    assert "('v1'," not in text  # значения пачки в лог не попадают


def test_cursor_logs_before_execute(caplog):
    """Порядок: строка «SQL: …» появляется ДО выполнения запроса."""
    calls = []

    class FakeCursor:
        def execute(self, sql, params=None):
            calls.append(("execute", sql))

        def executemany(self, sql, seq):
            calls.append(("executemany", sql))

        def fetchone(self):
            return ("row",)

        def close(self):
            pass

    monkey_log = caplog.at_level(logging.INFO, logger="sql")
    with monkey_log:
        cur = sql_logging.LoggingCursor(FakeCursor())
        orig_info = sql_logging.logger.info
        sql_logging.logger.info = lambda msg, *a: calls.append(("log", msg % a if a else msg))
        try:
            cur.execute("SELECT COUNT(*) FROM t")
            cur.executemany("INSERT INTO t VALUES (%s)", [("a",), ("b",)])
            assert cur.fetchone() == ("row",)  # делегирование через __getattr__
            cur.close()
        finally:
            sql_logging.logger.info = orig_info
    assert calls == [
        ("log", "SQL: SELECT COUNT(*) FROM t"),
        ("execute", "SELECT COUNT(*) FROM t"),
        ("log", "SQL: INSERT INTO t VALUES (%s) | executemany × 2 строк"),
        ("executemany", "INSERT INTO t VALUES (%s)"),
    ]


def test_connection_wraps_and_delegates():
    """wrap_connection: cursor() логирует, остальные методы делегируются."""
    calls = []

    class FakeCursor:
        def execute(self, sql, params=None):
            calls.append(sql)

        def close(self):
            pass

    class FakeConn:
        def cursor(self, buffered=None):
            calls.append(f"cursor(buffered={buffered})")
            return FakeCursor()

        def commit(self):
            calls.append("commit")

        def close(self):
            calls.append("close")

        def is_connected(self):
            return True

    conn = sql_logging.wrap_connection(FakeConn())
    assert isinstance(conn, sql_logging.LoggingConnection)
    cur = conn.cursor(buffered=True)
    assert isinstance(cur, sql_logging.LoggingCursor)
    cur.execute("SELECT 1")
    conn.commit()
    conn.close()
    assert conn.is_connected() is True  # делегирование метода-без-записи
    assert calls == ["cursor(buffered=True)", "SELECT 1", "commit", "close"]
    assert sql_logging.wrap_connection(conn) is conn  # повторно не заворачивается


def test_set_enabled_disables_logging(caplog):
    """set_enabled(False): SQL не пишется, execute работает как обычно."""
    executed = []

    class FakeCursor:
        def execute(self, sql, params=None):
            executed.append(sql)

        def close(self):
            pass

    try:
        sql_logging.set_enabled(False)
        with caplog.at_level(logging.INFO, logger="sql"):
            cur = sql_logging.LoggingCursor(FakeCursor())
            cur.execute("SELECT secret_setting")
        assert executed == ["SELECT secret_setting"]
        assert not [r for r in caplog.records if r.name == "sql"]
    finally:
        sql_logging.set_enabled(True)  # вернуть для остальных тестов
