"""Очистка SQLite-данных станка старше N дней (retention, по умолчанию 15).

Что удаляется
-------------
1. Измерения (таблица `Measurement` в файлах item.*.db) с TimeStamp
   старше `cleanup_retention_days` — ТОЛЬКО в файлах, которые уже
   полностью перенесены в MySQL (помечены 'ok' в кэше sync_state.json
   и с тех пор не менялись).
2. Запуски (таблица `ItemRun`), закончившиеся раньше порога, у которых
   не осталось ни одного измерения.
3. Каталоги партий «N YYYY_MM_DD МСК» целиком — если дата в имени каталога
   старше порога, все item-файлы в нём синхронизированы и ни один файл
   не изменялся дольше порога (cleanup_remove_empty_dirs=1).

Безопасность
------------
* файлы, не помеченные как полностью синхронизированные, не трогаются:
  данные, которые ещё не попали в MySQL, удалить невозможно;
* файл, занятый ПО станка (блокировка SQLite), пропускается — попытка
  повторится при следующей очистке без потери данных;
* строки с нераспознанным форматом даты консервативно сохраняются;
* удаление выполняется одной транзакцией с busy_timeout: при занятой
  базе операция отменяется целиком (rollback), файл не повреждается;
* VACUUM (реальное освобождение места в файле) по умолчанию выключен —
  включайте только при остановленном ПО станка.

Запуск
------
* автоматически: фоновым воркером раз в cleanup_interval_hours часов
  (первая очистка — после первого успешного цикла синхронизации);
* вручную из веб-интерфейса: кнопка «Очистить SQLite сейчас» (админ);
* из консоли: python tools/cleanup_now.py или python -m sqlite_cleanup.
"""
from __future__ import annotations

import datetime
import glob
import logging
import os
import re
import shutil
import sqlite3

logger = logging.getLogger(__name__)

#: удаляем строки из SQLite пакетами по столько Id
DELETE_CHUNK = 500

#: имя каталога партии: «7 2026_01_05 МСК-001»
DIRNAME_PATTERN = re.compile(r'^(\d+)\s+(\d{4}_\d{2}_\d{2})\s+(.+)$')


def file_signature(path):
    """Сигнатура файла (mtime, size) для отслеживания изменений."""
    st = os.stat(path)
    return [round(st.st_mtime, 3), st.st_size]

#: форматы даты/времени, которые пишет ПО станка и старые версии БД
TIMESTAMP_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%Y.%m.%d %H:%M:%S",
    "%d.%m.%y %H:%M",
)


def parse_timestamp(value) -> "datetime.datetime | None":
    """Парсит дату/время из полей TimeStamp/StartDate/StopDate.

    Возвращает None, если значение пустое или формат неизвестен —
    такие строки очистка консервативно сохраняет.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidates = [text]
    if len(text) > 19:
        # «2026-01-05 10:00:00.123» — пробуем базовую часть без дробей
        candidates.append(text[:19])
    for candidate in candidates:
        for fmt in TIMESTAMP_FORMATS:
            try:
                return datetime.datetime.strptime(candidate, fmt)
            except ValueError:
                continue
    return None


def parse_dirname_date(dirname) -> "datetime.datetime | None":
    """Дата из имени каталога партии «N YYYY_MM_DD МСК» или None."""
    match = DIRNAME_PATTERN.match(dirname)
    if not match:
        return None
    try:
        return datetime.datetime.strptime(match.group(2), "%Y_%m_%d")
    except ValueError:
        return None


def _is_locked(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def delete_old_rows(db_path, cutoff: datetime.datetime, *,
                    sqlite_timeout: float = 3.0, vacuum: bool = False) -> dict:
    """Удаляет из item-файла измерения и «пустые» запуски старше cutoff.

    Возвращает dict со счётчиками:
      measurements / runs  — сколько строк удалено (после успешного commit);
      recent               — сколько измерений осталось (свежие или с
                             нераспознанной датой — консервативно);
      locked               — база была занята (ничего не удалено);
      error                — текст ошибки SQLite (кроме блокировки);
      vacuumed             — выполнен VACUUM (файл сжат).
    """
    result = {"measurements": 0, "runs": 0, "recent": 0, "locked": False,
              "error": None, "vacuumed": False}
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=sqlite_timeout)
        conn.execute(f"PRAGMA busy_timeout={int(sqlite_timeout * 1000)}")
        cur = conn.cursor()

        # --- измерения старше порога ---------------------------------
        cur.execute("SELECT Id, TimeStamp FROM Measurement")
        rows = cur.fetchall()
        old_ids = []
        recent = 0
        for row_id, ts in rows:
            parsed = parse_timestamp(ts)
            if parsed is None:
                recent += 1     # неизвестный формат — консервативно сохраняем
                continue
            if parsed < cutoff:
                old_ids.append(row_id)
            else:
                recent += 1
        result["recent"] = recent
        deleted_meas = 0
        for i in range(0, len(old_ids), DELETE_CHUNK):
            chunk = old_ids[i:i + DELETE_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            cur.execute(f"DELETE FROM Measurement WHERE Id IN ({placeholders})", chunk)
            deleted_meas += cur.rowcount

        # --- запуски, у которых не осталось измерений ----------------
        cur.execute("SELECT Id, StopDate FROM ItemRun")
        run_rows = cur.fetchall()
        cur.execute("SELECT DISTINCT RunId FROM Measurement")
        remaining_runs = {r[0] for r in cur.fetchall()}
        old_run_ids = []
        for run_id, stop_date in run_rows:
            if run_id in remaining_runs:
                continue  # остались измерения — запуск живой
            parsed = parse_timestamp(stop_date)
            if parsed is None:
                continue  # незакрытый/нестандартный запуск не трогаем
            if parsed < cutoff:
                old_run_ids.append(run_id)
        deleted_runs = 0
        for i in range(0, len(old_run_ids), DELETE_CHUNK):
            chunk = old_run_ids[i:i + DELETE_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            cur.execute(f"DELETE FROM ItemRun WHERE Id IN ({placeholders})", chunk)
            deleted_runs += cur.rowcount

        conn.commit()
        result["measurements"] = deleted_meas
        result["runs"] = deleted_runs
    except sqlite3.Error as e:
        if _is_locked(e):
            result["locked"] = True
        else:
            result["error"] = f"{type(e).__name__}: {e}"
        if conn is not None:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        return result
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    # VACUUM отдельно: он сжимает файл, но требует эксклюзивную блокировку
    if vacuum and result["measurements"]:
        try:
            conn = sqlite3.connect(db_path, timeout=sqlite_timeout)
            conn.execute(f"PRAGMA busy_timeout={int(sqlite_timeout * 1000)}")
            conn.execute("VACUUM")
            result["vacuumed"] = True
        except sqlite3.Error as e:
            if _is_locked(e):
                result["locked"] = True  # строки уже удалены, сжатие — позже
            else:
                result["error"] = f"VACUUM: {type(e).__name__}: {e}"
        finally:
            if conn is not None:
                conn.close()
    return result


def cleanup_sqlite(root_path, file_state: dict, *, retention_days: int = 15,
                   remove_empty_dirs: bool = True, vacuum: bool = False,
                   sqlite_timeout: float = 3.0,
                   now: "datetime.datetime | None" = None) -> dict:
    """Очищает данные SQLite старше retention_days в каталоге станка.

    file_state — кэш обработанных файлов (содержимое sync_state.json):
    очищенные файлы помечаются новой сигнатурой, записи о несуществующих
    файлах удаляются. Возвращает словарь со статистикой.
    """
    stats = {
        "scanned_dirs": 0, "files_checked": 0, "unsynced_skipped": 0,
        "files_cleaned": 0, "measurements_deleted": 0, "runs_deleted": 0,
        "vacuumed_files": 0, "locked_files": [], "errors": [],
        "dirs_removed": [],
    }
    if now is None:
        now = datetime.datetime.now()
    cutoff = now - datetime.timedelta(days=retention_days)

    root = str(root_path or "")
    if not root or not os.path.isdir(root):
        stats["errors"].append(f"Каталог данных не найден: {root or '(пусто)'}")
        return stats

    for entry in sorted(os.listdir(root)):
        dir_path = os.path.join(root, entry)
        if not os.path.isdir(dir_path):
            continue
        stats["scanned_dirs"] += 1
        dir_has_files = False   # в каталоге есть item-файлы
        dir_synced = True       # все item-файлы полностью синхронизированы
        dir_recent = False      # станок писал в каталог недавно

        for item_file in sorted(glob.glob(os.path.join(dir_path, "item.*.db"))):
            stats["files_checked"] += 1
            dir_has_files = True
            try:
                sig = file_signature(item_file)
            except OSError:
                dir_synced = False
                continue
            key = os.path.abspath(item_file)
            prev = file_state.get(key)
            if not (prev and prev[:2] == sig and prev[-1] == "ok"):
                # файл не полностью синхронизирован: данные могли ещё
                # не попасть в MySQL — удалять нельзя
                stats["unsynced_skipped"] += 1
                dir_synced = False
                continue

            res = delete_old_rows(item_file, cutoff,
                                  sqlite_timeout=sqlite_timeout, vacuum=vacuum)
            if res["locked"]:
                stats["locked_files"].append(item_file)
                dir_synced = False
                continue
            if res["error"]:
                stats["errors"].append(f"{os.path.basename(item_file)}: {res['error']}")
                dir_synced = False
                continue
            if res["measurements"] or res["runs"]:
                stats["files_cleaned"] += 1
                stats["measurements_deleted"] += res["measurements"]
                stats["runs_deleted"] += res["runs"]
                # файл изменился — обновляем сигнатуру, чтобы следующий
                # цикл синхронизации не перечитывал его зря
                try:
                    file_state[key] = file_signature(item_file) + ["ok"]
                except OSError:
                    pass
            if res["vacuumed"]:
                stats["vacuumed_files"] += 1
            if res.get("recent"):
                dir_recent = True   # в файле остались данные свежее порога

        # каталог целиком старше порога и «спит» — удаляем вместе с конфигом
        dir_date = parse_dirname_date(entry)
        if (remove_empty_dirs and dir_has_files and dir_synced
                and not dir_recent and dir_date is not None and dir_date < cutoff):
            try:
                shutil.rmtree(dir_path)
                stats["dirs_removed"].append(entry)
                logger.info(f"Каталог удалён (данные старше {retention_days} дн.): {entry}")
            except OSError as e:
                stats["errors"].append(f"{entry}: не удалось удалить каталог: {e}")

    # записи о файлах, которых больше нет (каталоги удалены вручную/нами)
    for key in [k for k in file_state if not os.path.isfile(k)]:
        file_state.pop(key, None)
    return stats


def stats_summary(stats: dict) -> str:
    """Однострочное человекочитаемое резюме очистки (для лога и почты)."""
    parts = [
        f"каталогов: {stats.get('scanned_dirs', 0)}",
        f"файлов проверено: {stats.get('files_checked', 0)}",
    ]
    if stats.get("measurements_deleted"):
        parts.append(f"измерений удалено: {stats['measurements_deleted']}")
    if stats.get("runs_deleted"):
        parts.append(f"запусков удалено: {stats['runs_deleted']}")
    if stats.get("dirs_removed"):
        parts.append(f"каталогов удалено: {len(stats['dirs_removed'])}")
    if stats.get("unsynced_skipped"):
        parts.append(f"несинхронизированных пропущено: {stats['unsynced_skipped']}")
    if stats.get("locked_files"):
        parts.append(f"занятых станком: {len(stats['locked_files'])}")
    if stats.get("errors"):
        parts.append(f"ошибок: {len(stats['errors'])}")
    return "; ".join(parts)


def cleanup_details(stats: dict) -> str:
    """Многострочный отчёт для письма/журнала."""
    lines = [stats_summary(stats)]
    if stats.get("dirs_removed"):
        lines.append("Удалённые каталоги:")
        for name in stats["dirs_removed"][:20]:
            lines.append(f"  {name}")
    if stats.get("locked_files"):
        lines.append("Файлы заняты ПО станка (повтор при следующей очистке):")
        for path in stats["locked_files"][:10]:
            lines.append(f"  {os.path.basename(path)}")
    if stats.get("errors"):
        lines.append("Ошибки:")
        for err in stats["errors"][:10]:
            lines.append(f"  {err}")
    return "\n".join(lines)


def main_cli(argv=None) -> int:
    """CLI очистки: python -m sqlite_cleanup [опции] (обёртка tools/cleanup_now.py)."""
    import argparse

    parser = argparse.ArgumentParser(
        description="TCH2200: удаление SQLite-данных старше N дней (retention)")
    parser.add_argument("--settings", default="settings.cfg", help="файл настроек")
    parser.add_argument("--path", default=None,
                        help="каталог данных станка (по умолчанию RunFileDirectory из MySQL-настроек)")
    parser.add_argument("--days", type=int, default=None,
                        help="порог в днях (по умолчанию cleanup_retention_days, 15)")
    parser.add_argument("--vacuum", action="store_true",
                        help="сжать файлы после удаления (VACUUM; ПО станка должно быть остановлено)")
    parser.add_argument("--yes", action="store_true", help="не спрашивать подтверждение")
    args = parser.parse_args(argv)

    from config_loader import get_bool, get_int, load_settings, read_or_create_settings
    from To_msql import load_file_state, save_file_state

    config = read_or_create_settings(args.settings)
    days = args.days or get_int(config, "cleanup_retention_days", 15) or 15
    sqlite_timeout = get_int(config, "sqlite_timeout", 3) or 3
    vacuum = args.vacuum or get_bool(config, "cleanup_vacuum", False)
    remove_empty_dirs = get_bool(config, "cleanup_remove_empty_dirs", True)

    root_path = args.path
    if not root_path:
        try:
            import mysql.connector
            conn = mysql.connector.connect(
                host=config["host"], user=config["user"],
                password=config["password"], database=config["database"],
                charset=config.get("charset", "cp1251"))
            settings = load_settings(conn, config["serial"])
            root_path = settings.get("RunFileDirectory")
            conn.close()
        except Exception as e:  # noqa: BLE001
            print(f"Не удалось получить RunFileDirectory из MySQL: {e}")
            print("Укажите каталог вручную: --path E:\\ТЧХ2200")
            return 2
    if not root_path or not os.path.isdir(root_path):
        print(f"Каталог данных не найден: {root_path}")
        return 2

    state_file = str(config.get("sync_state_file", "sync_state.json")).strip() or "sync_state.json"
    file_state = load_file_state(state_file)

    if not args.yes:
        answer = input(f"Удалить данные SQLite старше {days} дней "
                       f"из «{root_path}»? [y/N] ")
        if answer.strip().lower() not in ("y", "yes", "д", "да"):
            print("Отменено.")
            return 1

    stats = cleanup_sqlite(root_path, file_state, retention_days=days,
                           remove_empty_dirs=remove_empty_dirs,
                           vacuum=vacuum, sqlite_timeout=sqlite_timeout)
    save_file_state(state_file, file_state)
    print(cleanup_details(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
