"""Разовая конвертация таблиц TCH2200 из MyISAM в InnoDB.

Почему: MyISAM блокирует таблицу целиком на время вставки/ALTER, поэтому во
время импорта партии веб-интерфейс «висит» (SELECT COUNT(*) и списки на
«Обзоре» ждут освобождения таблицы). InnoDB позволяет читать и писать
одновременно — дашборд открывается сразу, даже посреди импорта.

Новые установки создают таблицы сразу в InnoDB (To_msql.py). Для уже
существующей базы выполните этот скрипт ОДИН раз (при остановленной
синхронизации):

    python tools/convert_to_innodb.py           # показать, что будет сделано
    python tools/convert_to_innodb.py --yes     # выполнить конвертацию

Конвертация каждой таблицы — ALTER TABLE ... ENGINE=InnoDB: MySQL копирует
данные (для больших таблиц это может занять несколько минут), содержимое
сохраняется. Таблицы авторизации (users, users_roles_id) не трогаются — они
маленькие и не конфликтуют с импортом.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mysql.connector  # noqa: E402
from mysql.connector import Error as MySQLError  # noqa: E402

from config_loader import read_or_create_settings  # noqa: E402

# таблицы данных TCH2200, участвующие в импорте и чтении веб-интерфейсом
TCH2200_TABLES = (
    "tch2200_msk_id",
    "tch2200_item_run",
    "tch2200_measurement_data",
    "sync_log",
    "files",
    "saunders",
)


def convert(config: dict, *, apply: bool) -> int:
    """Конвертирует таблицы; возвращает число изменённых."""
    conn = mysql.connector.connect(
        host=config.get("host"), user=config.get("user"),
        password=config.get("password"), database=config.get("database"),
        charset=config.get("charset", "cp1251"),
        connection_timeout=int(str(config.get("web_db_connect_timeout", "") or 10)))
    try:
        cur = conn.cursor()
        cur.execute("SHOW TABLES")
        existing = {row[0] for row in cur.fetchall()}
        cur.close()

        todo = []
        for table in TCH2200_TABLES:
            if table not in existing:
                print(f"  - {table}: отсутствует, пропущена")
                continue
            cur = conn.cursor()
            cur.execute(
                "SELECT ENGINE FROM information_schema.tables "
                "WHERE table_schema = %s AND table_name = %s",
                (config.get("database"), table))
            row = cur.fetchone()
            cur.close()
            engine = (row[0] if row else "?").lower()
            if engine == "innodb":
                print(f"  - {table}: уже InnoDB")
            else:
                todo.append((table, engine))

        if not todo:
            print("Конвертация не требуется: все таблицы уже в InnoDB.")
            return 0

        for table, engine in todo:
            if not apply:
                print(f"  потребуется: ALTER TABLE {table} ENGINE=InnoDB "
                      f"(сейчас {engine})")
            else:
                print(f"  ALTER TABLE {table} ({engine} -> InnoDB)...", flush=True)
                cur = conn.cursor()
                cur.execute(f"ALTER TABLE {table} ENGINE=InnoDB")
                cur.close()
                conn.commit()
                print(f"    готово: {table}")
        return len(todo)
    finally:
        conn.close()


def main_cli(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    apply = "--yes" in argv
    config = read_or_create_settings(
        os.environ.get("TCH2200_SETTINGS", "settings.cfg"))
    print(f"База: {config.get('host')}/{config.get('database')} "
          f"(charset {config.get('charset', 'cp1251')})")
    changed = convert(config, apply=apply)
    if changed and not apply:
        print(f"\nНужна конвертация {changed} табл. Запустите ещё раз с --yes "
              "при остановленной синхронизации.")
    elif changed:
        print("\nГотово. Перезапустите веб-интерфейс и синхронизацию.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
