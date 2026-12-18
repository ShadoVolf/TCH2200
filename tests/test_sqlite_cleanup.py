"""Тесты очистки SQLite-данных старше N дней (sqlite_cleanup.py).

Все проверки детерминированы: «текущее» время задаётся аргументом now=,
данные генерируются tests/make_batch.py (та же схема, что пишет ПО станка).
"""
from __future__ import annotations

import datetime
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from make_batch import append_measurements, corrupt_file, make_batch_dir  # noqa: E402

from sqlite_cleanup import (  # noqa: E402
    cleanup_sqlite,
    delete_old_rows,
    parse_dirname_date,
    parse_timestamp,
)
from To_msql import file_signature  # noqa: E402

# «Сейчас» фиксировано, чтобы тесты не зависели от даты запуска
NOW = datetime.datetime(2026, 12, 16, 12, 0, 0)
OLD_DIR_DATE = "2026_01_05"        # сильно старше порога 15 дней
FRESH_TS = ["2026-12-15 10:00:00", "2026-12-15 10:01:00", "2026-12-15 10:02:00"]
OLD_TS = ["2026-01-05 10:00:00", "2026-01-05 10:01:00", "2026-01-05 10:02:00"]


def synced_state(item_file: Path) -> dict:
    """Кэш file_state с пометкой «файл полностью синхронизирован»."""
    return {os.path.abspath(item_file): file_signature(item_file) + ["ok"]}


def counts(item_file: Path) -> tuple[int, int]:
    conn = sqlite3.connect(item_file)
    try:
        meas = conn.execute("SELECT COUNT(*) FROM Measurement").fetchone()[0]
        runs = conn.execute("SELECT COUNT(*) FROM ItemRun").fetchone()[0]
    finally:
        conn.close()
    return meas, runs


# ------------------------------------------------------------------ парсер
def test_parse_timestamp_formats():
    assert parse_timestamp("2026-01-05 10:00:00") == datetime.datetime(2026, 1, 5, 10)
    assert parse_timestamp("2026-01-05 10:00:00.123") == datetime.datetime(2026, 1, 5, 10)
    assert parse_timestamp("2026-01-05T10:00:00") == datetime.datetime(2026, 1, 5, 10)
    assert parse_timestamp("05.01.2026 10:00") == datetime.datetime(2026, 1, 5, 10)
    assert parse_timestamp(None) is None
    assert parse_timestamp("") is None
    assert parse_timestamp("мусор") is None


def test_parse_dirname_date():
    assert parse_dirname_date("7 2026_01_05 МСК-001") == datetime.datetime(2026, 1, 5)
    assert parse_dirname_date("не каталог") is None


# ------------------------------------------------------- базовая очистка
def test_deletes_only_old_measurements(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    append_measurements(item_file, FRESH_TS)  # свежие данные в старом каталоге
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15,
                           remove_empty_dirs=False, now=NOW)

    assert stats["measurements_deleted"] == 3
    assert stats["runs_deleted"] == 0           # у запуска остались свежие данные
    assert stats["dirs_removed"] == []
    meas, runs = counts(item_file)
    assert (meas, runs) == (3, 1)               # остались только свежие
    # сигнатура файла обновлена — синхронизация не будет перечитывать зря
    entry = state[os.path.abspath(item_file)]
    assert entry[:2] == file_signature(item_file) and entry[-1] == "ok"


def test_deletes_old_runs_without_measurements(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    # второй запуск, завершённый давно и без измерений
    conn = sqlite3.connect(item_file)
    conn.execute(
        "INSERT INTO ItemRun (Id, BatchUid, StartDate, StopDate, Duration, State) "
        "VALUES (2, 'uid-123', '2026-01-06 11:00:00', '2026-01-06 11:10:00', 600, 'OK')")
    conn.commit()
    conn.close()
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15,
                           remove_empty_dirs=False, now=NOW)

    assert stats["measurements_deleted"] == 3
    assert stats["runs_deleted"] == 2           # оба запуска старые и пустые
    assert counts(item_file) == (0, 0)


def test_unparseable_timestamp_is_kept(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    append_measurements(item_file, ["неизвестный формат"])
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15, now=NOW)

    assert stats["measurements_deleted"] == 3   # старые удалены
    meas, runs = counts(item_file)
    assert meas == 1                            # нераспознанная строка сохранена
    assert runs == 1                            # у запуска остались данные


def test_fresh_data_is_kept(tmp_path):
    d = make_batch_dir(tmp_path, date="2026_12_15")
    item_file = d / "item.1.db"
    #make_batch_dir пишет дату 2026-01-05 — переписываем метки времени на свежие
    conn = sqlite3.connect(item_file)
    for i, ts in enumerate(FRESH_TS):
        conn.execute("UPDATE Measurement SET TimeStamp = ? WHERE Id = ?", (ts, i + 1))
    conn.execute("UPDATE ItemRun SET StopDate = ?", (FRESH_TS[-1],))
    conn.commit()
    conn.close()
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15, now=NOW)

    assert stats["measurements_deleted"] == 0
    assert stats["runs_deleted"] == 0
    assert counts(item_file) == (3, 1)


# ------------------------------------------------------------- безопасность
def test_unsynced_files_are_not_touched(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"

    stats = cleanup_sqlite(tmp_path, {}, retention_days=15, now=NOW)

    assert stats["unsynced_skipped"] == 1
    assert stats["measurements_deleted"] == 0
    assert counts(item_file) == (3, 1)


def test_stale_signature_is_not_touched(tmp_path):
    """Файл изменился после синхронизации — очистка его пропускает."""
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    state = synced_state(item_file)
    append_measurements(item_file, FRESH_TS)  # файл изменился после 'ok'
    # сигнатура в state больше не совпадает с файлом

    stats = cleanup_sqlite(tmp_path, state, retention_days=15, now=NOW)

    assert stats["unsynced_skipped"] == 1
    assert stats["measurements_deleted"] == 0


def test_corrupt_file_reported_not_crashed(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    corrupt_file(item_file)
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15, now=NOW)

    assert len(stats["errors"]) == 1
    assert stats["measurements_deleted"] == 0
    assert stats["dirs_removed"] == []          # при ошибке каталог не удаляем


def test_delete_old_rows_locked_flag(tmp_path):
    """Блокировка SQLite (EXCLUSIVE-замок другого соединения) ->
    locked=True, без удаления и без исключения."""
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"

    holder = sqlite3.connect(item_file)
    try:
        holder.execute("BEGIN EXCLUSIVE")   # имитация занятой базы станком
        result = delete_old_rows(item_file, NOW - datetime.timedelta(days=15),
                                 sqlite_timeout=0.2)
    finally:
        holder.rollback()
        holder.close()

    assert result["locked"] is True
    assert result["measurements"] == 0
    assert counts(item_file) == (3, 1)          # данные не тронуты


# ------------------------------------------------------- каталоги партий
def set_old_mtime(path: Path) -> None:
    ts = datetime.datetime(2026, 1, 5).timestamp()
    os.utime(path, (ts, ts))


def test_removes_old_sleeping_directory(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    # старое mtime ДО снимка сигнатуры: файл давно не менялся
    set_old_mtime(item_file)
    set_old_mtime(d / "batch.1.config.db")
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15,
                           remove_empty_dirs=True, now=NOW)

    assert stats["dirs_removed"] == [d.name]
    assert not d.exists()
    assert os.path.abspath(item_file) not in state   # запись о файле удалена


def test_keeps_old_directory_with_recent_writes(tmp_path):
    d = make_batch_dir(tmp_path, date=OLD_DIR_DATE)
    item_file = d / "item.1.db"
    append_measurements(item_file, FRESH_TS)  # станок писал недавно -> mtime свежий
    state = synced_state(item_file)

    stats = cleanup_sqlite(tmp_path, state, retention_days=15,
                           remove_empty_dirs=True, now=NOW)

    assert stats["dirs_removed"] == []
    assert d.exists()


def test_keeps_directory_without_item_files(tmp_path):
    d = tmp_path / f"5 {OLD_DIR_DATE} МСК-002"
    d.mkdir()
    (d / "batch.5.config.db").write_bytes(b"x")  # только конфиг, item-файлов нет

    stats = cleanup_sqlite(tmp_path, {}, retention_days=15,
                           remove_empty_dirs=True, now=NOW)

    assert stats["dirs_removed"] == []
    assert d.exists()


def test_missing_data_directory_reported(tmp_path):
    stats = cleanup_sqlite(tmp_path / "нет_такого", {}, retention_days=15, now=NOW)
    assert len(stats["errors"]) == 1
