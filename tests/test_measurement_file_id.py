"""Простановка File_ID в измерениях tch2200_measurement_data.

Проблема: sync переносил измерения без привязки к files — колонка File_ID
оставалась NULL, и читатели (DashBoard), сопоставляющие измерения с файлом
по File_ID, видели 0 строк либо посторонние данные. Теперь:
  - новым измерениям проставляется File_ID записи files (msk_RunId.db);
  - старые NULL-строки запуска дозаполняются (backfill, идемпотентно);
  - колонка File_ID включена в DDL и в список автодобавляемых колонок.

Тесты без реального MySQL — FakeMySQLConn/FakeCursor из test_sync_fixes.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import To_msql  # noqa: E402
from make_batch import make_batch_dir  # noqa: E402
from test_sync_fixes import (  # noqa: E402
    FakeCursor,
    FakeMySQLConn,
    measurement_columns_for,
)


class ParamRecordingCursor(FakeCursor):
    """FakeCursor + запись (sql, params) каждого execute."""

    def execute(self, sql, params=None):
        self._conn.executed_params.append((sql, params))
        super().execute(sql, params)


class RecordingMySQLConn(FakeMySQLConn):
    def __init__(self, meas_columns=()):
        super().__init__(meas_columns)
        self.executed_params = []

    def cursor(self):
        return ParamRecordingCursor(self)


@pytest.fixture(autouse=True)
def reset_measurement_columns_cache():
    """Кэш колонок глобальный — сбрасываем до/после каждого теста."""
    To_msql._measurement_columns_cache = None
    yield
    To_msql._measurement_columns_cache = None


def measurement_inserts(conn):
    return [(sql, values) for sql, values in conn.executemany_params
            if "INSERT IGNORE INTO tch2200_measurement_data" in sql]


def file_id_updates(conn):
    return [(sql, params) for sql, params in conn.executed_params
            if sql.lstrip().startswith("UPDATE tch2200_measurement_data")]


def test_insert_includes_file_id_column(tmp_path):
    d = make_batch_dir(tmp_path)
    conn = RecordingMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4", {})

    inserts = measurement_inserts(conn)
    assert inserts, "вставка измерений не выполнена"
    sql, values = inserts[0]
    assert "`File_ID`" in sql
    # каждое измерение получило File_ID созданной записи files (MSK-001_1.db)
    file_id = conn.files[("MSK-001_1.db", 1)]
    assert values, "пакет значений пуст"
    for row in values:
        assert row[-1] == file_id


def test_new_measurements_file_id_matches_files_record(tmp_path):
    """File_ID измерений = ID записи files именно этого запуска."""
    d = make_batch_dir(tmp_path)
    conn = RecordingMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4", {})

    # files для запуска RunId=1 создана в этом же цикле
    assert ("MSK-001_1.db", 1) in conn.files
    file_id = conn.files[("MSK-001_1.db", 1)]
    sql, values = measurement_inserts(conn)[0]
    file_id_idx = sql.replace("`", "").split("(")[1].split(")")[0] \
        .replace(" ", "").split(",").index("File_ID")
    for row in values:
        assert row[file_id_idx] == file_id


def test_backfill_update_executed_for_run(tmp_path):
    """После вставки измерений NULL-строки запуска дозаполняются."""
    d = make_batch_dir(tmp_path)
    conn = RecordingMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4", {})

    file_id = conn.files[("MSK-001_1.db", 1)]
    updates = file_id_updates(conn)
    assert updates, "backfill UPDATE не выполнен"
    sql, params = updates[0]
    assert "File_ID IS NULL" in sql
    assert params == (file_id, "MSK-001", 1)


def test_second_cycle_with_persisted_state_is_clean(tmp_path):
    """Повторный цикл с тем же file_state: item-файлы пропускаются,
    ни вставок измерений, ни backfill — идемпотентность сохранена."""
    d = make_batch_dir(tmp_path)
    conn = RecordingMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    file_state = {}
    To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4", file_state)
    To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4", file_state)

    assert len(measurement_inserts(conn)) == 1   # вставка измерений одна
    assert len(file_id_updates(conn)) == 1       # backfill один
    assert all(v[-1] == "ok" for v in file_state.values())


def test_ddl_and_autocreate_include_file_id():
    """File_ID есть и в DDL новой таблицы, и в списке автодобавляемых колонок."""
    src = Path(To_msql.__file__).read_text(encoding="utf-8")
    assert "File_ID INTEGER(11) DEFAULT NULL" in src
    assert "'File_ID': 'INTEGER(11)'" in src
