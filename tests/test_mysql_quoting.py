"""Тесты экранирования имён колонок MySQL (ошибка 1064 с колонками C0-0).

Новая прошивка станции пишет в item.*.db колонки с дефисами («C0-0»,
«C0-0_UNIT»...). Без бэктиков MariaDB разбирает «C0-0» как вычитание и
INSERT падает с синтаксической ошибкой 1064. Тесты не требуют MySQL:
коннектор подменяется заглушкой, проверяется сгенерированный SQL.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from make_batch import make_batch_dir
import To_msql
from To_msql import (collect_item_runs_and_measurements,
                      ensure_measurement_columns, insert_item_runs_batch,
                      insert_measurements_batch, quote_ident)
import sqlite3
from pathlib import Path


@pytest.fixture(autouse=True)
def _reset_columns_cache():
    """Кэш колонок общий — сбрасываем между тестами."""
    To_msql._measurement_columns_cache = None
    yield
    To_msql._measurement_columns_cache = None


def _fake_mysql(existing_columns=None):
    """Заглушка коннектора: собирает все выполненные SQL-запросы.

    existing_columns — множество колонок, «уже существующих» в MySQL.
    """
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value = cursor
    if existing_columns is None:
        cursor.fetchone.return_value = None
    else:
        # SHOW COLUMNS возвращает строки; fetchone -> None означает «нет»
        def fetchall_side_effect():
            if cursor.execute.call_args and 'SHOW COLUMNS' in cursor.execute.call_args[0][0]:
                return [(c,) for c in existing_columns]
            return []
        cursor.fetchall.side_effect = fetchall_side_effect
    return conn, cursor


def test_quote_ident_escapes_backticks():
    assert quote_ident('C0-0') == '`C0-0`'
    assert quote_ident('C0-0_UNIT') == '`C0-0_UNIT`'
    assert quote_ident('a`b') == '`a``b`'  # бэктик внутри имени удваивается


def test_insert_measurements_quotes_columns():
    """INSERT для измерений обязан экранировать имена колонок с дефисами."""
    conn, cursor = _fake_mysql(existing_columns={
        'C0-0', 'C0-0_UNIT', 'C0-0_STATUS', 'C0-1', 'C0-1_UNIT',
        'C0-1_STATUS', 'C0C1', 'C0C1_UNIT', 'C0C1_STATUS',
        'msk_name', 'batch_id'})
    measurements = [{
        'C0-0': 1.0, 'C0-0_UNIT': 'pF', 'C0-0_STATUS': 'OK',
        'C0-1': 2.0, 'C0-1_UNIT': 'pF', 'C0-1_STATUS': 'OK',
        'C0C1': 3.0, 'C0C1_UNIT': 'pF', 'C0C1_STATUS': 'OK',
        'msk_name': 'MSK-1', 'batch_id': 1,
    }]
    insert_measurements_batch(conn, measurements, {})
    sql = cursor.executemany.call_args[0][0]
    assert '`C0-0`' in sql and '`C0-0_UNIT`' in sql and '`C0C1`' in sql
    # ровно чётное число бэктиков (все имена закрыты)
    assert sql.count('`') % 2 == 0
    # исходные небезопасные имена не должны попадать в SQL как есть
    assert 'C0-0,' not in sql and '(C0-0' not in sql
    # колонки уже есть — ALTER'ов быть не должно
    executed = [c[0][0] for c in cursor.execute.call_args_list]
    assert not [s for s in executed if s.startswith('ALTER TABLE')]


def test_insert_item_runs_quotes_columns():
    conn, cursor = _fake_mysql()
    item_runs = [{
        'RunId': 1, 'msk_name': 'MSK-1', 'batch_id': 1, 'msk_id': 1,
        'StartDate': '2026-01-05 10:00:00', 'StopDate': '2026-01-05 10:05:00',
        'Duration': 300, 'State': 'OK', 'ToleranceId': 1, 'Tolerance': 5.0,
        'FileName': 'spc.spc', 'ReferenceFrequency': 5e6, 'Mode': 'CL',
        'ReferenceCL': 12.0, 'Power': 10.0, 'Resistance': 50.0,
        'ActiveNetwork': 'A', 'PL': 'PL1',
    }]
    insert_item_runs_batch(conn, item_runs, {})
    sql = cursor.executemany.call_args[0][0]
    assert '`RunId`' in sql and '`msk_name`' in sql
    assert sql.count('`') % 2 == 0


def test_ensure_measurement_columns_adds_missing():
    """Колонок нет в MySQL — добавляются ALTER'ами с экранированными именами."""
    conn, cursor = _fake_mysql(existing_columns=set())
    ensure_measurement_columns(conn, [('C0-0', 1.5), ('C0-0_UNIT', 'pF')])
    executed = [c[0][0] for c in cursor.execute.call_args_list]
    alter_sqls = [s for s in executed if s.startswith('ALTER TABLE')]
    assert len(alter_sqls) == 2
    assert '`C0-0` DOUBLE' in alter_sqls[0]
    assert '`C0-0_UNIT` TEXT' in alter_sqls[1]


def test_ensure_measurement_columns_skips_existing():
    conn, cursor = _fake_mysql(existing_columns={'C0-0'})
    ensure_measurement_columns(conn, [('C0-0', 1.5)])
    executed = [c[0][0] for c in cursor.execute.call_args_list]
    assert not [s for s in executed if s.startswith('ALTER TABLE')]


def test_collect_measurements_keeps_hyphen_columns(tmp_path: Path):
    """Чтение реального item.*.db с колонками C0-0: имена сохраняются как есть."""
    d = make_batch_dir(tmp_path)
    item_file = d / "item.1.db"
    conn = sqlite3.connect(item_file)
    row = conn.execute('SELECT "C0-0", "C0-0_UNIT", "C0C1" FROM Measurement').fetchone()
    conn.close()
    assert row[0] == 1.0e-12 and row[1] == 'pF'

    runs, meas, ok = collect_item_runs_and_measurements(
        item_file, 'uid-123', 1, 'MSK-001', 1)
    assert ok and len(meas) == 3
    for i, m in enumerate(meas):
        assert 'C0-0' in m and 'C0-0_UNIT' in m and 'C0C1' in m
        assert m['C0-0'] == 1.0e-12 + i and m['C0-0_UNIT'] == 'pF'
        assert m['C0-1'] == 1.1e-12 + i and m['C0C1'] == 2.2e-12 + i


def test_full_insert_with_real_item_file(tmp_path: Path):
    """Сквозной тест: item.*.db -> collect -> INSERT с экранированными именами."""
    d = make_batch_dir(tmp_path)
    item_file = d / "item.1.db"
    runs, meas, ok = collect_item_runs_and_measurements(
        item_file, 'uid-123', 1, 'MSK-001', 1)
    assert ok

    conn, cursor = _fake_mysql(existing_columns=set())  # все колонки «отсутствуют»
    insert_measurements_batch(conn, meas, {})
    sql = cursor.executemany.call_args[0][0]
    assert '`C0-0`' in sql and '`C0-0_UNIT`' in sql
    assert sql.count('`') % 2 == 0
    # значения переданы позиционно, доля плейсхолдеров равна числу колонок
    placeholders = sql[sql.index('VALUES'):].count('%s')
    values = cursor.executemany.call_args[0][1]
    assert placeholders == len(values[0]) == len(meas[0])
