"""Тесты исправлений синхронизации SQLite -> MySQL (issue #1).

Проверяются:
* файл item.*.db помечается 'ok' в кэше ТОЛЬКО после успешного commit —
  при сбое вставок или коммита файл остаётся непомеченным и данные не
  теряются (раньше файл помечался сразу после чтения, и сбой MySQL
  приводил к вечной потере измерений: файл больше не менялся);
* повтор каталога после переподключения не задваивает статистику;
* колонки INSERT объединяются по всем измерениям батча (разные схемы
  item-файлов в одной партии больше не дают KeyError/потерю колонок);
* ensure_measurement_columns сбрасывает кэш при ошибке ALTER;
* new_records_count/visible_stats (sync_service) не считают skipped_files
  новыми данными;
* _values_equal (sync_config) не даёт ложных расхождений 2 vs 2.0;
* конфигурационная SQLite открывается read-only;
* PK tch2200_measurement_data включает serial (DDL), миграция существующих
  таблиц — только при явном migrate_measurement_pk.

Тесты не требуют MySQL: используется заглушка соединения.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from mysql.connector import Error as MySQLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import To_msql  # noqa: E402
import sync_config  # noqa: E402
import sync_service  # noqa: E402
from make_batch import make_batch_dir  # noqa: E402


@pytest.fixture(autouse=True)
def reset_measurement_columns_cache():
    """Кэш колонок глобальный — сбрасываем до/после каждого теста."""
    To_msql._measurement_columns_cache = None
    yield
    To_msql._measurement_columns_cache = None


def measurement_columns_for(item_file):
    """Колонки tch2200_measurement_data для заглушки MySQL (все известны —
    ALTER не требуется): колонки Measurement + служебные поля синхронизации.
    """
    conn = sqlite3.connect(str(item_file))
    cur = conn.cursor()
    cur.execute("SELECT * FROM Measurement LIMIT 1")
    cur.fetchone()
    cols = [d[0] for d in cur.description if d[0] != "Id"]
    conn.close()
    extra = ["serial", "msk_name", "batch_id", "msk_id", "RunId", "Position",
             "ThermalProfileId", "ThermalProfileName", "PalletName",
             "FileName", "ReferenceFrequency"]
    return cols + [c for c in extra if c not in cols]


class FakeCursor:
    """Курсор-заглушка: маршрутизация SELECT/SHOW, счётчики вставок."""

    def __init__(self, conn):
        self._conn = conn
        self.lastrowid = 0
        self.rowcount = 0
        self._fetchone = None
        self._fetchall = None

    def execute(self, sql, params=None):
        self._conn.note(sql, params, cursor=self)
        sql_l = sql.lstrip()
        if sql_l.startswith("SHOW COLUMNS FROM tch2200_measurement_data"):
            self._fetchall = [(c,) for c in self._conn.meas_columns]
        elif sql_l.startswith("SHOW KEYS FROM tch2200_measurement_data"):
            self._fetchall = []      # serial в PK нет — миграция требуется
        elif sql_l.startswith("SELECT ID FROM tch2200_msk_id"):
            msk_id = self._conn.msk_ids.get((params[0], params[1], params[2]))
            self._fetchone = (msk_id,) if msk_id else None
        elif sql_l.startswith("SELECT ID FROM files"):
            file_id = self._conn.files.get((params[0], params[1]))
            self._fetchone = (file_id,) if file_id else None
        elif sql_l.startswith("SELECT N FROM saunders"):
            self._fetchone = (1,) if params[0] in self._conn.saunders else None
        return None

    def executemany(self, sql, seq_params):
        self._conn.note(sql, None, cursor=self)
        values = list(seq_params)
        self._conn.executemany_params.append((sql, values))
        self.rowcount = len(values)
        return None

    def fetchone(self):
        return self._fetchone

    def fetchall(self):
        return self._fetchall

    def close(self):
        pass


class FakeMySQLConn:
    """Заглушка MySQL: помнит вставки msk_id/files/saunders, умеет падать."""

    def __init__(self, meas_columns=()):
        self.meas_columns = list(meas_columns)
        self.executed = []
        self.executemany_params = []
        self.commits = 0
        self.rollbacks = 0
        self.reconnects = 0
        self.fail_substrings = {}     # подстрока SQL -> на сколько запросов упасть
        self.fail_commit_no = None    # номер commit, на котором упасть
        self.msk_ids = {}             # (msk, date, batch) -> id
        self.files = {}               # (name, program_id) -> file_id
        self.saunders = set()         # file_id

    def fail_on(self, sql_sub, times=1):
        self.fail_substrings[sql_sub] = times

    def note(self, sql, params=None, cursor=None):
        self.executed.append(sql)
        for sub, times in list(self.fail_substrings.items()):
            if times > 0 and sub in sql:
                self.fail_substrings[sub] = times - 1
                raise MySQLError(f"fake failure: {sub}")
        sql_l = sql.lstrip()
        if sql_l.startswith("INSERT INTO tch2200_msk_id"):
            key = (params[0], params[1], params[8])
            self.msk_ids[key] = len(self.msk_ids) + 1
            if cursor is not None:
                cursor.lastrowid = self.msk_ids[key]
        elif sql_l.startswith("INSERT INTO files"):
            self.files[(params[0], params[2])] = 100 + len(self.files)
            if cursor is not None:
                cursor.lastrowid = self.files[(params[0], params[2])]
        elif sql_l.startswith("INSERT INTO saunders"):
            self.saunders.add(params[4])

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        if self.fail_commit_no is not None and self.commits == self.fail_commit_no:
            raise MySQLError("fake commit failure")

    def rollback(self):
        self.rollbacks += 1

    def reconnect(self):
        self.reconnects += 1

    def is_connected(self):
        return True


# ------------------------------------------------------ пометка 'ok' после commit
def test_process_directory_marks_file_only_after_commit(tmp_path):
    d = make_batch_dir(tmp_path)
    conn = FakeMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    file_state = {}
    dir_global, dir_msk = To_msql._process_msk_directory(
        conn, str(d), d.name, 1, 2, "1.2.3.4", file_state)

    assert dir_global["measurements"] == 3
    assert dir_global["item_run"] == 1
    assert dir_global["files_inserted"] == 1
    assert dir_global["saunders_inserted"] == 1
    assert dir_msk["MSK-001"]["measurements"] == 3
    # файл помечен 'ok' и только после успешного commit каталога
    keys = list(file_state.keys())
    assert len(keys) == 1 and keys[0].endswith("item.1.db")
    assert file_state[keys[0]][-1] == "ok"
    assert conn.commits >= 2  # commit в get_or_create_msk_id + commit каталога


def test_file_not_marked_when_insert_fails(tmp_path):
    d = make_batch_dir(tmp_path)
    conn = FakeMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    conn.fail_on("INSERT IGNORE INTO tch2200_measurement_data")
    file_state = {}
    with pytest.raises(MySQLError):
        To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4",
                                       file_state)
    # файл НЕ помечен: следующий цикл перечитает и перенесёт данные
    assert file_state == {}


def test_file_not_marked_when_directory_commit_fails(tmp_path):
    d = make_batch_dir(tmp_path)
    conn = FakeMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    conn.fail_commit_no = 2  # 1-й commit — внутри get_or_create_msk_id
    file_state = {}
    with pytest.raises(MySQLError):
        To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4",
                                       file_state)
    assert file_state == {}


def test_retry_after_failure_marks_file(tmp_path):
    d = make_batch_dir(tmp_path)
    conn = FakeMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    conn.fail_on("INSERT IGNORE INTO tch2200_measurement_data")
    file_state = {}
    with pytest.raises(MySQLError):
        To_msql._process_msk_directory(conn, str(d), d.name, 1, 2, "1.2.3.4",
                                       file_state)
    assert file_state == {}
    # «следующий цикл»: сбоя больше нет — файл перенесён и помечен
    dir_global, _ = To_msql._process_msk_directory(
        conn, str(d), d.name, 1, 2, "1.2.3.4", file_state)
    assert dir_global["measurements"] == 3
    assert all(v[-1] == "ok" for v in file_state.values())
    # пакет измерений записан ровно один раз (неудавшийся не считается)
    meas_inserts = [sql for sql, vals in conn.executemany_params
                    if "tch2200_measurement_data" in sql]
    assert len(meas_inserts) == 1


# ----------------------------------------------- статистика повтора каталога
def test_stats_not_doubled_after_retry(tmp_path):
    d = make_batch_dir(tmp_path)
    conn = FakeMySQLConn(meas_columns=measurement_columns_for(d / "item.1.db"))
    conn.fail_on("INSERT IGNORE INTO tch2200_measurement_data")
    file_state = {}
    global_stats, _ = To_msql.run_migration(
        conn, str(tmp_path), 1, 2, "1.2.3.4", file_state=file_state)

    assert conn.reconnects == 1        # был ровно один повтор каталога
    assert global_stats["measurements"] == 3   # не 6 — двойной учёт устранён
    assert global_stats["item_run"] == 1       # не 2
    # вставки files/saunders из прерванной попытки не потерялись (MyISAM: commit no-op)
    assert ("MSK-001_1.db", 1) in conn.files
    assert conn.saunders
    assert all(v[-1] == "ok" for v in file_state.values())


# ------------------------------------------------- смешанные схемы item-файлов
def test_union_columns_mixed_schemas():
    conn = FakeMySQLConn(meas_columns=["A", "B", "msk_name"])
    measurements = [{"A": 1, "msk_name": "M"},
                    {"A": 2, "B": 3, "msk_name": "M"}]
    inserted = To_msql.insert_measurements_batch(conn, measurements, {})
    assert inserted == 2
    sql, values = conn.executemany_params[-1]
    assert "`A`" in sql and "`B`" in sql
    # колонка B отсутствовала у первого измерения — дополняется None
    assert values == [(1, "M", None), (2, "M", 3)]


# ------------------------------------------------- кэш колонок при сбое ALTER
def test_ensure_measurement_columns_resets_cache_on_error():
    conn = FakeMySQLConn(meas_columns=["serial"])
    conn.fail_on("ALTER TABLE tch2200_measurement_data ADD COLUMN")
    To_msql._measurement_columns_cache = None
    with pytest.raises(MySQLError):
        To_msql.ensure_measurement_columns(conn, [("C0-0", 3.3)])
    # кэш сброшен: следующий пакет сделает SHOW COLUMNS заново
    assert To_msql._measurement_columns_cache is None


# --------------------------------------- skipped_files не новые записи (web)
def test_new_records_count_excludes_skipped():
    stats = {"measurements": 5, "item_run": 2, "skipped_files": 2500}
    assert sync_service.new_records_count(stats) == 7
    assert sync_service.visible_stats(stats) == {"measurements": 5,
                                                  "item_run": 2}


# --------------------------------------- типизированное сравнение конфигурации
def test_values_equal_type_aware():
    eq = sync_config._values_equal
    assert eq(2, 2.0)            # int и float — одно значение
    assert eq("1", 1)            # числовая строка и число
    assert eq(None, None)
    assert not eq(None, "")
    assert not eq(None, 0)
    assert not eq(0, None)
    assert eq("abc", "abc")
    assert not eq("abc", "abd")
    assert not eq("2", 2.5)


# ----------------------------------------- конфигурационная база открывается ro
def test_get_sqlite_connection_readonly(tmp_path):
    db = tmp_path / "config.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE t (Id INTEGER)")
    c.commit()
    c.close()
    conn = sync_config.get_sqlite_connection(str(db))
    assert conn is not None
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO t VALUES (1)")
    conn.close()


# ------------------------------------------- PK c serial и гейтинг миграции
def test_measurement_pk_ddl_includes_serial():
    src = Path(To_msql.__file__).read_text(encoding="utf-8")
    assert "PRIMARY KEY (msk_name, batch_id, RunId, TimeStamp, serial)" in src


def test_create_tables_pk_migration_gated():
    conn = FakeMySQLConn()
    To_msql.create_mysql_tables_if_not_exist(conn, migrate_pk=False)
    assert not any("DROP PRIMARY KEY" in s for s in conn.executed)

    conn2 = FakeMySQLConn()
    To_msql.create_mysql_tables_if_not_exist(conn2, migrate_pk=True)
    assert any("DROP PRIMARY KEY" in s for s in conn2.executed)
