"""Логирование SQL-запросов в консоль перед выполнением.

Каждый запрос MySQL пишется в журнал (logger 'sql', уровень INFO) ДО
выполнения: «зависший» запрос виден в консоли как последняя строка
«SQL: …», после которой нет завершения этапа и нет ошибки — например,
SELECT «Обзора», вставший в очередь за импортом на MyISAM, печатается
и 10 секунд молчит до «Обзор: ошибка БД … max_statement_time exceeded».

Текст запроса ужимается до одной строки и обрезается до MAX_SQL_LEN,
параметры — до MAX_PARAMS_LEN (executemany печатает только число строк,
без самих значений). Подключение: обёртка вокруг соединения
mysql.connector — sql_logging.wrap_connection(conn) сразу после
connect(); обёртка прозрачна для кода (commit/rollback/reconnect/close/
is_connected/fetchone/fetchall/lastrowid/rowcount передаются исходному
объекту). Ключ настройки: sql_log_enabled (по умолчанию 1 — включено).
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger("sql")

#: максимальная длина текста запроса и параметров в строке лога
MAX_SQL_LEN = 400
MAX_PARAMS_LEN = 300

_enabled = True
_WHITESPACE = re.compile(r"\s+")


def set_enabled(value: bool) -> None:
    """Включить/выключить логирование SQL (настройка sql_log_enabled)."""
    global _enabled
    _enabled = bool(value)


def _shorten(text, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def log_sql(sql, params=None, many: int | None = None) -> None:
    """Записать запрос в журнал перед выполнением."""
    if not _enabled:
        return
    parts = [_shorten(_WHITESPACE.sub(" ", str(sql)).strip(), MAX_SQL_LEN)]
    if many is not None:
        parts.append(f"executemany × {many} строк")
    if params:
        parts.append(f"параметры: {_shorten(params, MAX_PARAMS_LEN)}")
    logger.info("SQL: %s", " | ".join(parts))


class LoggingCursor:
    """Курсор-обёртка: каждый запрос пишется в журнал до выполнения."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, operation, params=None):
        log_sql(operation, params)
        return self._cursor.execute(operation, params)

    def executemany(self, operation, seq_params):
        count = len(seq_params) if hasattr(seq_params, "__len__") else None
        log_sql(operation, None, many=count)
        return self._cursor.executemany(operation, seq_params)

    def __getattr__(self, name):
        if name == "_cursor":  # до завершения __init__ — без рекурсии
            raise AttributeError(name)
        return getattr(self._cursor, name)


class LoggingConnection:
    """Соединение-обёртка: cursor() возвращает логирующий курсор."""

    def __init__(self, connection):
        self._connection = connection

    def cursor(self, *args, **kwargs):
        return LoggingCursor(self._connection.cursor(*args, **kwargs))

    def __getattr__(self, name):
        if name == "_connection":  # до завершения __init__ — без рекурсии
            raise AttributeError(name)
        return getattr(self._connection, name)


def wrap_connection(connection):
    """Обернуть соединение и все его курсоры логированием SQL."""
    if isinstance(connection, LoggingConnection):
        return connection  # уже обёрнуто — повторно не заворачиваем
    return LoggingConnection(connection)
