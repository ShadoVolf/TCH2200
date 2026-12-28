"""Тесты синхронизации скриншотов TCH2200 (screen_sync.py).

Проверяется портированный с JavaSync_New цикл ScreenShotSync:

* синтетические экраны с той же геометрией окна «ТНХ 2200» (тулбар
  y≈100..135, статус-бар y≈1020..1031, поля Actual/Set справа) и теми
  же шаблонами глифов, что собраны с реальных скриншотов станции:
  состояние процесса по зелёной иконке кнопок запуска (RUN/STOP),
  OCR полей температур статус-бара (Actual/Set), аннотирование;
* пустой экран (камера не найдена);
* parse_temp;
* контроль выхода на температуру (WARNING/ERROR/возврат в допуск,
  троттлинг повторов) на ScreenShotWorker без запуска потока;
* очистка старых файлов скриншотов (retention).

Тесты не требуют MySQL и не захватывают реальный экран.
"""
from __future__ import annotations

import sys
import datetime
import os
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image  # noqa: E402

from screen_sync import (TCH2200ScreenAnalyzer, ChamberInfo, ScreenShotWorker,  # noqa: E402
                         parse_temp, GLYPHS)

CFG = {"host": "h", "user": "u", "password": "p", "database": "d",
       "charset": "cp1251", "port": "3306", "serial": "004",
       "screenshot_directory": "", "screenshot_retention_days": "7"}


# ------------------------------------------------------------ синтетические экраны
def test_analyze_run_and_temps():
    """Работающая камера: RUN, Actual/Set распознаны, рамки найдены."""
    img = _synthetic_screen(running=True, actual="60.08", set_v="60.00")
    res = TCH2200ScreenAnalyzer.analyze(img)
    assert len(res.chambers) == 1
    ch = res.chambers[0]
    assert ch.running is True
    assert ch.actual_text == "60.08"
    assert ch.set_text == "60.00"
    assert ch.actual_temp == 60.08
    assert ch.set_temp == 60.0
    assert ch.ind_rect and ch.act_rect and ch.set_rect


def test_analyze_stop():
    """Остановленная камера: STOP (доступен «Запуск»)."""
    img = _synthetic_screen(running=False, actual="49.99", set_v="50.00")
    res = TCH2200ScreenAnalyzer.analyze(img)
    ch = res.chambers[0]
    assert ch.running is False
    assert ch.actual_text == "49.99"
    assert ch.set_text == "50.00"
    assert ch.actual_temp == 49.99
    assert ch.set_temp == 50.0


def test_annotate_returns_png():
    """Аннотированный скриншот — корректный PNG не пустого размера."""
    img = _synthetic_screen(running=True, actual="-4.99", set_v="-5.00")
    res = TCH2200ScreenAnalyzer.analyze(img)
    png = TCH2200ScreenAnalyzer.annotate(img, res)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 5000


# ------------------------------------------------------------ синтетика
def _stamp_text(px, x, y, text, glyph=GLYPHS, color=(0, 0, 0)):
    """Печатает текст шаблонами глифов (для синтетических экранов)."""
    cx = x
    for ch in text:
        if ch == " ":
            cx += 4
            continue
        bm = glyph[ch][0]
        for row_i, row in enumerate(bm):
            for col_i, cell in enumerate(row):
                if cell == "#":
                    px[cx + col_i, y + row_i] = color
        cx += len(bm[0]) + 2
    return cx


def _synthetic_screen(running: bool, actual="-4.99", set_v="-5.00"):
    """Синтетический экран 1920x1080: тулбар + статус-бар с температурами."""
    from PIL import ImageDraw
    img = Image.new("RGB", (1920, 1080), (240, 240, 240))
    d = ImageDraw.Draw(img)
    # тулбар: светлая панель
    d.rectangle([0, 100, 700, 135], fill=(240, 240, 240))
    px = img.load()
    if running:
        # зелёный квадрат «Остановить запуск» (x 249..260, y 108..119)
        for yy in range(108, 120):
            for xx in range(249, 261):
                px[xx, yy] = (120, 160, 60)
    else:
        # зелёный треугольник «Дополнительный запуск» (x 12..21, y 108..118)
        for yy in range(108, 119):
            for xx in range(12, 22):
                if xx - 12 <= (yy - 108):  # грубый треугольник
                    px[xx, yy] = (120, 160, 60)
    # статус-бар (строка y 1020..1031): поле-заглушка | Actual °C | Set °C | Rate
    y = 1020
    _stamp_text(px, 1478, y, "00:00")
    _stamp_text(px, 1560, y, f"{actual} \u00b0C")
    _stamp_text(px, 1623, y, f"{set_v} \u00b0C")
    _stamp_text(px, 1686, y, "0.00 \u00b0C")
    return img


def test_empty_screen_no_camera():
    """Пустой экран: камер нет, проблема не ставится (снимок есть)."""
    img = Image.new("RGB", (1920, 1080), (240, 240, 240))
    res = TCH2200ScreenAnalyzer.analyze(img)
    assert res.chambers == []
    assert res.problem == ""
    assert res.width == 1920 and res.height == 1080


def test_capture_none_sets_problem():
    res = TCH2200ScreenAnalyzer.analyze(None)
    assert res.width == 0
    assert res.problem
    assert res.chambers == []


# --------------------------------------------------------------- parse_temp
def test_parse_temp():
    assert parse_temp("-40.00") == -40.0
    assert parse_temp("-5.00") == -5.0
    assert parse_temp("60.08") == 60.08
    assert parse_temp("Off") is None
    assert parse_temp("?") is None
    assert parse_temp("") is None
    assert parse_temp(None) is None
    assert parse_temp("-60.00.") == -60.0  # хвостовая точка отбрасывается


def test_status_row_fields():
    """Строка статуса содержит поля сервера как у W2200."""
    ch = ChamberInfo(1)
    ch.running = True
    ch.set_text = "-5.00"
    ch.actual_text = "-4.99"
    ch.set_temp = -5.0
    ch.actual_temp = -4.99
    row = ch.status_row()
    assert row["Camera"] == "1"
    assert row["Status"] == "RUN"
    assert row["Set"] == "-5.00"
    assert row["Actual"] == "-4.99"
    assert row["Alarm"] == "OK"
    assert row["DateTime"]


# ---------------------------------------------------- контроль температуры
class _FakeMail:
    def __init__(self):
        self.warnings = []
        self.errors = []

    def warning(self, subject, body=""):
        self.warnings.append((subject, body))
        return True

    def error(self, subject, body=""):
        self.errors.append((subject, body))
        return True


def _worker() -> ScreenShotWorker:
    w = ScreenShotWorker(dict(CFG))
    w.temp_dt = 3.0
    w.warn_min = 10
    w.err_min = 30
    return w


def _chamber(running=True, set_v=-5.0, actual=-9.0):
    ch = ChamberInfo(1)
    ch.running = running
    ch.set_temp = set_v
    ch.actual_temp = actual
    return ch


def test_temperature_control_warning_then_error():
    """dt=3.0: 15 мин вне допуска -> WARNING, 35 мин -> ERROR (как W2200)."""
    w = _worker()
    mail = _FakeMail()
    start = datetime.datetime(2026, 12, 22, 10, 0, 0)
    # 5 мин — ещё в пределах deltaTime
    assert w._check_temperature(_chamber(), mail, start) == "OK"
    t15 = start + datetime.timedelta(minutes=15)
    assert w._check_temperature(_chamber(), mail, t15) == "WARNING"
    assert len(mail.warnings) == 1
    # повтор на 20-й минуте — троттлится (не чаще 30 мин)
    t20 = start + datetime.timedelta(minutes=20)
    assert w._check_temperature(_chamber(), mail, t20) == "WARNING"
    assert len(mail.warnings) == 1
    # 35 мин — ERROR
    t35 = start + datetime.timedelta(minutes=35)
    assert w._check_temperature(_chamber(), mail, t35) == "ERROR"
    assert len(mail.errors) == 1


def test_temperature_control_back_in_tolerance():
    """Возврат в допуск сбрасывает счётчик; следующее отклонение — заново."""
    w = _worker()
    mail = _FakeMail()
    start = datetime.datetime(2026, 12, 22, 10, 0, 0)
    # первый цикл вне допуска — счётчик стартует, тревоги ещё нет
    assert w._check_temperature(_chamber(), mail, start) == "OK"
    t12 = start + datetime.timedelta(minutes=12)
    assert w._check_temperature(_chamber(), mail, t12) == "WARNING"
    # вернулись в допуск
    assert w._check_temperature(_chamber(actual=-5.5), mail, t12) == "OK"
    assert w._deviation_since is None
    # снова вне допуска, но меньше deltaTime — счётчик пошёл заново
    t13 = start + datetime.timedelta(minutes=13)
    assert w._check_temperature(_chamber(), mail, t13) == "OK"


def test_temperature_control_stopped_camera_ignored():
    """Стоящая камера не контролируется (как у W2200)."""
    w = _worker()
    mail = _FakeMail()
    now = datetime.datetime(2026, 12, 22, 10, 0, 0)
    assert w._check_temperature(_chamber(running=False), mail, now) == "OK"
    assert mail.warnings == []


# ----------------------------------------------------------- retention-очистка
def test_retention_removes_old_files(tmp_path):
    w = _worker()
    w.retention_days = 7
    w.directory = str(tmp_path)
    old = tmp_path / "TCH2200_004_20260101_000000.png"
    old.write_bytes(b"png")
    stamp = time.time() - 8 * 86400
    os.utime(old, (stamp, stamp))
    fresh = tmp_path / "TCH2200_004_29991231_235959.png"
    fresh.write_bytes(b"png")
    # MySQL недоступен — очистка файлов не должна падать
    w._cleanup_retention()
    assert not old.exists()
    assert fresh.exists()


def test_status_reflects_worker_state():
    w = _worker()
    st = w.status()
    assert st["alive"] is False
    assert st["cycle_count"] == 0
    assert st["chambers"] == []
    assert st["has_shot"] is False


# ------------------------------------------ серверное отражение: таблицы W2200
# С 2026-12-28 статусы и скрины пишутся в те же таблицы, что у JavaSync_New /
# Main: w2200_status (статусы), w2200_screens (журнал скриншотов) и НОВАЯ
# w2200_last_screen (последний текущий скрин: имя файла + картинка).
from screen_sync import (build_status_tables, TABLE_STATUS, TABLE_SCREENS,  # noqa: E402
                          TABLE_LAST_SCREEN, ScreenResult)


class _FakeCursor:
    """Курсор-запись: сохраняет SQL и параметры, fetchone — из fake-соединения."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=None):
        self.conn.sqls.append(" ".join(sql.split()))
        self.conn.params.append(params)

    def fetchone(self):
        return self.conn.row

    def close(self):
        pass


class _FakeMysql:
    """Соединение-запись для проверки SQL серверного отражения."""

    def __init__(self, row=None):
        self.sqls = []
        self.params = []
        self.row = row
        self.commits = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def is_connected(self):
        return True


_NOW = datetime.datetime(2026, 12, 28, 12, 30, 0)


def _w2200_worker():
    w = _worker()
    w._options_id = 17
    w.mysql_conn = _FakeMysql()
    return w


def test_table_names_are_w2200():
    """Таблицы отражения — таблицы W2200, как в JavaSync_New / Main."""
    assert TABLE_STATUS == "w2200_status"
    assert TABLE_SCREENS == "w2200_screens"
    assert TABLE_LAST_SCREEN == "w2200_last_screen"


def test_build_status_tables_creates_w2200_tables():
    """Создаются w2200_status / w2200_screens / w2200_last_screen."""
    conn = _FakeMysql()
    build_status_tables(conn)
    joined = ";\n".join(conn.sqls)
    for name in (TABLE_STATUS, TABLE_SCREENS, TABLE_LAST_SCREEN):
        assert f"CREATE TABLE IF NOT EXISTS {name}" in joined
    # новый последний скрин: имя файла + картинка (MEDIUMBLOB)
    last = [s for s in conn.sqls if TABLE_LAST_SCREEN in s][0]
    assert "FileName" in last and "ScreenShot MEDIUMBLOB" in last
    assert "PRIMARY KEY (Program_ID)" in last
    # прежние таблицы TCH2200 не создаются
    assert "tch2200_screen_status" not in joined
    assert "tch2200_screen_shot" not in joined


def test_send_status_row_writes_w2200_status():
    """Строка статуса — INSERT в w2200_status (как UploadScreenShot у W2200)."""
    w = _w2200_worker()
    row = ChamberInfo(1)
    row.running = True
    row.set_text = "-5.00"
    row.actual_text = "-4.99"
    row.set_temp = -5.0
    row.actual_temp = -4.99
    res = ScreenResult()
    assert w._send_status_row(row.status_row(), res, "TCH2200_004_1.png", _NOW) is True
    sql = w.mysql_conn.sqls[0]
    assert sql.startswith(f"INSERT INTO {TABLE_STATUS}")
    assert "`Set`" in sql  # колонка Set — в обратных кавычках
    params = w.mysql_conn.params[0]
    assert params[0] == "17"        # Program_ID — ID из program_options_id
    assert params[3] == "RUN"
    assert params[9] == "2026-12-28 12:30:00"  # DateTime (ГГГГ-ММ-ДД — сортируемо)
    assert w.mysql_conn.commits == 1


def test_send_screen_row_writes_w2200_screens():
    """Метаданные скриншота — INSERT в w2200_screens (как storeScreen у Main)."""
    w = _w2200_worker()
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    assert w._send_screen_row(png, "TCH2200_004_1.png", _NOW,
                               has_warning=True, has_error=False) is True
    sql = w.mysql_conn.sqls[0]
    assert sql.startswith(f"INSERT INTO {TABLE_SCREENS}")
    assert "FileName" in sql and "HasWarning" in sql
    params = w.mysql_conn.params[0]
    assert params[2] == "TCH2200_004_1.png"
    assert params[3] == len(png)
    assert params[4] == "1" and params[5] == "0"


def test_send_shot_upserts_w2200_last_screen():
    """Последний текущий скрин — UPSERT в w2200_last_screen (имя + картинка)."""
    w = _w2200_worker()
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 50
    assert w._send_shot(png, "TCH2200_004_1.png", _NOW) is True
    sql = w.mysql_conn.sqls[0]
    assert sql.startswith(f"INSERT INTO {TABLE_LAST_SCREEN}")
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "`ScreenShot`=VALUES(`ScreenShot`)" in sql
    params = w.mysql_conn.params[0]
    # (Program_ID, Serial, IP, FileName, Size, ScreenShot, DateTime, ServerTime)
    assert params[0] == "17"
    assert params[1] == "004"
    assert params[3] == "TCH2200_004_1.png"
    assert params[5] == png


def test_program_id_fallback_to_serial():
    """Нет program_options_id — Program_ID = серийный номер."""
    w = _w2200_worker()
    w._options_id = None
    assert w._program_id() == "004"
    w._options_id = 42
    assert w._program_id() == "42"


def test_get_last_shot_reads_w2200_last_screen():
    """После перезапуска скрин берётся из w2200_last_screen (по Program_ID)."""
    png = b"\x89PNG\r\n\x1a\n" + b"z" * 30
    w = _w2200_worker()
    w.mysql_conn.row = (png,)
    w.last_shot = None
    w._shot_loaded_from_db = False
    got = w.get_last_shot()
    assert got == png
    assert all(s.startswith(f"SELECT ScreenShot FROM {TABLE_LAST_SCREEN}")
               for s in w.mysql_conn.sqls)
