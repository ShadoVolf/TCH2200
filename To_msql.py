import os
import glob
import json
import sqlite3
import logging
import time
import datetime
import urllib.parse
import mysql.connector
from mysql.connector import Error as MySQLError
from tabulate import tabulate
from collections import Counter
from config_loader import get_bool, get_int, read_or_create_settings, load_settings
from sync_config import create_config_tables, sync_config_from_sqlite
from sqlite_cleanup import (DIRNAME_PATTERN, cleanup_details, cleanup_sqlite,
                            file_signature, stats_summary)
from mail_logger import MailLoggingHandler, init_mail_logger
from sql_logging import set_enabled as set_sql_log, wrap_connection

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

BATCH_SIZE = 1000
PROGRESS_BAR_LENGTH = 20

# Кэш известных колонок tch2200_measurement_data (заполняется в
# ensure_measurement_columns после первого SHOW COLUMNS).
_measurement_columns_cache = None

# Таймаут ожидания блокировки SQLite при чтении файлов станка (сек).
# Переопределяется из settings.cfg (sqlite_timeout) в main().
SQLITE_TIMEOUT = 3.0


def set_sqlite_timeout(seconds) -> None:
    """Устанавливает таймаут чтения SQLite из настроек."""
    global SQLITE_TIMEOUT
    try:
        SQLITE_TIMEOUT = max(1.0, float(seconds))
    except (TypeError, ValueError):
        SQLITE_TIMEOUT = 3.0


# ---------- Кэш обработанных файлов (устранение задержек записи) ----------
# Каждый цикл перечитываются ТОЛЬКО новые/изменённые item.*.db: без кэша
# время цикла росло вместе с объёмом данных, и новые измерения всё дольше
# ждали записи (периодические задержки). INSERT IGNORE делает повторное
# чтение безопасным, но медленным; кэш его просто не требует.

def load_file_state(state_file):
    """Загружает кэш обработанных файлов: путь -> [mtime, size, 'ok']."""
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
        return {}


def save_file_state(state_file, state) -> None:
    """Сохраняет кэш обработанных файлов атомарно (tmp + os.replace)."""
    tmp = state_file + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, state_file)
    except OSError as e:
        logger.warning(f"Не удалось сохранить кэш файлов {state_file}: {e}")


def open_sqlite_readonly(db_path):
    """Открывает SQLite в режиме read-only с коротким таймаутом.

    Режим read-only гарантирует, что синхронизация не берёт блокировки
    записи и не тормозит ПО станка; если файл заблокирован станком,
    ожидание ограничено SQLITE_TIMEOUT секундами, после чего файл
    пропускается до следующего цикла (без ошибки всего скана).
    """
    path_uri = urllib.parse.quote(os.path.abspath(db_path).replace("\\", "/"))
    uri = f"file:{path_uri}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)
    conn.row_factory = sqlite3.Row
    return conn


def column_exists(cursor, table, column):
    cursor.execute(f"SHOW COLUMNS FROM {table} LIKE %s", (column,))
    return cursor.fetchone() is not None


def quote_ident(name):
    """Экранирует имя колонки/таблицы для MySQL (бэктики).

    Имена колонок в item.*.db приходят со станции и могут содержать дефисы
    (например, «C0-0», «C0-0_UNIT» после смены прошивки). Без экранирования
    MariaDB разбирает «C0-0» как выражение «C0 минус 0» и запрос падает
    с синтаксической ошибкой 1064.
    """
    return '`' + str(name).replace('`', '``') + '`'


def guess_column_type(value):
    """Подбирает MySQL-тип для значения, пришедшего из SQLite-колонки."""
    if isinstance(value, bool):
        return 'TINYINT(1)'
    if isinstance(value, int):
        return 'BIGINT'
    if isinstance(value, float):
        return 'DOUBLE'
    return 'TEXT'


def ensure_measurement_columns(mysql_conn, columns):
    """Добавляет недостающие колонки в tch2200_measurement_data.

    item.*.db разных версий ПО станции имеют разный набор колонок
    (например, новые «C0-0», «C0-0_UNIT», «C0-0_STATUS»). Чтобы данные
    не терялись, недостающие колонки создаются автоматически по типу
    значения (тип берётся по первому не-None значению батча, а не по
    первому попавшемуся — раньше None давал TEXT для числовой колонки).
    Список известных колонок кэшируется, чтобы не делать SHOW COLUMNS
    на каждый пакет вставки; при ошибке ALTER кэш сбрасывается —
    следующий пакет перечитает схему (колонку мог добавить другой
    процесс), иначе каталог падал бы каждый цикл до перезапуска.
    """
    global _measurement_columns_cache
    if _measurement_columns_cache is None:
        cursor = mysql_conn.cursor()
        try:
            cursor.execute("SHOW COLUMNS FROM tch2200_measurement_data")
            _measurement_columns_cache = {row[0] for row in cursor.fetchall()}
        finally:
            cursor.close()

    missing = [(col, val) for col, val in columns
               if col not in _measurement_columns_cache]
    if not missing:
        return

    cursor = mysql_conn.cursor()
    try:
        for col, sample_value in missing:
            cursor.execute(
                f"ALTER TABLE tch2200_measurement_data ADD COLUMN {quote_ident(col)} "
                f"{guess_column_type(sample_value)}")
            logger.info(f"Добавлена колонка {col} в tch2200_measurement_data")
            _measurement_columns_cache.add(col)
        mysql_conn.commit()
    except MySQLError as e:
        # кэш мог разойтись с реальной схемой (ALTER другим процессом и
        # т.п.) — сбрасываем: следующий пакет сделает SHOW COLUMNS заново
        _measurement_columns_cache = None
        mysql_conn.rollback()
        logger.error(f"Не удалось добавить колонки в tch2200_measurement_data: {e}")
        raise
    finally:
        cursor.close()


def _measurement_pk_has_serial(cursor):
    """Содержит ли PRIMARY KEY tch2200_measurement_data колонку serial.

    Без serial в PK два измерения разных позиций одного запуска,
    попавшие в одну и ту же секунду, неразличимы — второе значение
    молча съедается INSERT IGNORE.
    """
    try:
        cursor.execute(
            "SHOW KEYS FROM tch2200_measurement_data WHERE Key_name = 'PRIMARY'")
        return any(row[4] == 'serial' for row in cursor.fetchall())
    except MySQLError:
        # схему проверить не удалось — миграцию не запускаем
        return True


def create_mysql_tables_if_not_exist(mysql_conn, migrate_pk=False):
    cursor = mysql_conn.cursor()
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_msk_id (
                ID INTEGER PRIMARY KEY AUTO_INCREMENT,
                MSK_NAME VARCHAR(50),
                Create_Date VARCHAR(30),
                Count INTEGER,
                SPC_NAME VARCHAR(100),
                REF_F DOUBLE,
                POWER DOUBLE,
                POWER_R DOUBLE,
                REF_CL DOUBLE,
                Batch_ID INTEGER,
                UNIQUE KEY unique_msk_run (MSK_NAME, Create_Date, Batch_ID)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_item_run (
                ID INT AUTO_INCREMENT PRIMARY KEY,
                RunId INT NOT NULL,
                msk_name VARCHAR(50) NOT NULL,
                batch_id INT NOT NULL,
                msk_id INT NOT NULL,
                StartDate VARCHAR(30),
                StopDate VARCHAR(30),
                Duration INT,
                State VARCHAR(50),
                ToleranceId INT,
                Tolerance DOUBLE,
                FileName VARCHAR(255),
                ReferenceFrequency DOUBLE,
                Mode VARCHAR(50),
                ReferenceCL DOUBLE,
                Power DOUBLE,
                Resistance DOUBLE,
                ActiveNetwork VARCHAR(50),
                PL VARCHAR(50),
                UNIQUE KEY unique_run (msk_name, batch_id, RunId)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        cursor.execute("""
                    CREATE TABLE IF NOT EXISTS tch2200_measurement_data (
                        serial VARCHAR(50) NOT NULL,
                        msk_name VARCHAR(50) NOT NULL,
                        batch_id INT NOT NULL,
                        msk_id INT NOT NULL,
                        RunId INT NOT NULL,
                        TimeStamp VARCHAR(30) NOT NULL,
                        Temperature DOUBLE,
                        TemperatureSetPoint DOUBLE,
                        SoakTime DOUBLE,
                        Status VARCHAR(50),
                        Tolerance DOUBLE,
                        ActualFR DOUBLE,
                        ActualFL DOUBLE,
                        FR DOUBLE,
                        FR_STATUS VARCHAR(10),
                        FL DOUBLE,
                        FL_STATUS VARCHAR(10),
                        RR DOUBLE,
                        RR_STATUS VARCHAR(10),
                        RL DOUBLE,
                        RL_STATUS VARCHAR(10),
                        C0 DOUBLE,
                        C0_STATUS VARCHAR(10),
                        C1 DOUBLE,
                        C1_STATUS VARCHAR(10),
                        Q DOUBLE,
                        Q_STATUS VARCHAR(10),
                        L DOUBLE,
                        L_STATUS VARCHAR(10),
                        C0C1 DOUBLE,
                        C0C1_STATUS VARCHAR(10),
                        PWR DOUBLE,
                        PWR_STATUS VARCHAR(10),
                        TS DOUBLE,
                        TS_STATUS VARCHAR(10),
                        FRT DOUBLE,
                        FLT DOUBLE,
                        FRFIT DOUBLE,
                        FLFIT DOUBLE,
                        Mode VARCHAR(50),
                        PL VARCHAR(50),
                        ReferenceCL DOUBLE,
                        -- новые колонки из ItemRun
                        Position INT,
                        ThermalProfileId VARCHAR(50),
                        ThermalProfileName VARCHAR(255),
                        PalletName VARCHAR(255),
                        FileName VARCHAR(255),
                        ReferenceFrequency DOUBLE,
                        -- связка с files: DashBoard и внешние читатели
                        -- сопоставляют измерения с файлом по File_ID
                        File_ID INTEGER(11) DEFAULT NULL,
                        PRIMARY KEY (msk_name, batch_id, RunId, TimeStamp, serial)
                    ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
                """)
        if not column_exists(cursor, 'tch2200_measurement_data', 'msk_id'):
            cursor.execute("ALTER TABLE tch2200_measurement_data ADD COLUMN msk_id INT NOT NULL AFTER batch_id")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sync_log (
                ID INTEGER PRIMARY KEY AUTO_INCREMENT,
                Type CHAR(20),
                Program_ID INTEGER(11),
                Message CHAR(250),
                Date CHAR(100),
                IP CHAR(100)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # Таблица files
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS files (
                Name CHAR(100) DEFAULT NULL,
                Size CHAR(20) DEFAULT NULL,
                ID INTEGER(11) UNSIGNED NOT NULL AUTO_INCREMENT,
                ProgramID INTEGER(5) DEFAULT NULL,
                Time CHAR(50) DEFAULT NULL,
                Complete TINYINT(1) DEFAULT NULL,
                WriteBD TINYINT(1) DEFAULT NULL,
                MD5 CHAR(100) DEFAULT NULL,
                Machine_Type INTEGER(11) DEFAULT NULL,
                Chamber INTEGER(11) DEFAULT NULL,
                Archive TINYINT(1) DEFAULT 0,
                PRIMARY KEY (ID),
                UNIQUE KEY ID (ID),
                KEY files_idx1 (Name),
                KEY files_idx2 (MD5),
                KEY files_idx3 (Machine_Type)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # Таблица saunders
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS saunders (
                N INTEGER(11) UNSIGNED NOT NULL AUTO_INCREMENT,
                FileName CHAR(70) NOT NULL DEFAULT '',
                Size DOUBLE DEFAULT NULL,
                Machine CHAR(20) DEFAULT NULL,
                Date CHAR(100) DEFAULT NULL,
                File_ID INTEGER(11) DEFAULT NULL,
                Archive TINYINT(1) DEFAULT 0,
                PRIMARY KEY (N),
                UNIQUE KEY N (N)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        new_columns = {
            'Position': 'INT',
            'ThermalProfileId': 'VARCHAR(50)',
            'ThermalProfileName': 'VARCHAR(255)',
            'PalletName': 'VARCHAR(255)',
            'FileName': 'VARCHAR(255)',
            'ReferenceFrequency': 'DOUBLE',
            'File_ID': 'INTEGER(11)'
        }
        for col_name, col_type in new_columns.items():
            if not column_exists(cursor, 'tch2200_measurement_data', col_name):
                cursor.execute(
                    f"ALTER TABLE tch2200_measurement_data ADD COLUMN {quote_ident(col_name)} {col_type}")
                logger.info(f"Добавлена колонка {col_name} в tch2200_measurement_data")

        # PK с serial: измерения разных позиций одного запуска, попавшие в
        # одну и ту же секунду, различаются только serial — без него в PK
        # второе значение молча съедалось INSERT IGNORE. Перестройка PK
        # копирует большую таблицу MyISAM целиком (читатели блокируются на
        # минуты), поэтому для существующих таблиц выполняется ТОЛЬКО при
        # явном migrate_measurement_pk=1 в settings.cfg (в окно без
        # читателей); новые таблицы получают правильный PK сразу в DDL.
        if migrate_pk and not _measurement_pk_has_serial(cursor):
            cursor.execute(
                "ALTER TABLE tch2200_measurement_data "
                "DROP PRIMARY KEY, ADD PRIMARY KEY "
                "(msk_name, batch_id, RunId, TimeStamp, serial)")
            logger.info("PK tch2200_measurement_data расширен колонкой serial")

        mysql_conn.commit()
        logger.info("Таблицы MySQL проверены/созданы.")
    except MySQLError as e:
        logger.error(f"Ошибка при создании/изменении таблиц MySQL: {e}")
        raise
    finally:
        cursor.close()


def parse_dirname(dirname):
    match = DIRNAME_PATTERN.match(dirname)
    if match:
        return match.group(1), match.group(2), match.group(3).strip()
    return None


def get_batch_info(db_path):
    """Читает параметры партии из batch.*.config.db (read-only, с таймаутом).

    Файл открывается read-only с коротким таймаутом: занятый ПО станка
    конфиг не блокирует цикл синхронизации. При ошибке возвращает None —
    каталог будет повторён в следующем цикле.
    """
    conn = None
    try:
        conn = open_sqlite_readonly(db_path)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT Uid, FileName, ReferenceFrequency, Power, ReferenceCL, Resistance
            FROM Batch
        """)
        row = cursor.fetchone()
        return dict(row) if row else None
    except sqlite3.Error as e:
        logger.warning(f"Файл {db_path} не прочитан ({e}) — повтор в следующем цикле")
        return None
    finally:
        if conn is not None:
            conn.close()


def count_item_files(dir_path):
    return len(glob.glob(os.path.join(dir_path, "item.*.db")))


def get_or_create_msk_id(mysql_conn, msk_name, create_date, batch_id, msk_data, stats):
    cursor = mysql_conn.cursor()
    try:
        cursor.execute(
            "SELECT ID FROM tch2200_msk_id WHERE MSK_NAME = %s AND Create_Date = %s AND Batch_ID = %s",
            (msk_name, create_date, batch_id)
        )
        row = cursor.fetchone()
        if row:
            return row[0]
        cursor.execute("""
            INSERT INTO tch2200_msk_id
            (MSK_NAME, Create_Date, Count, SPC_NAME, REF_F, POWER, POWER_R, REF_CL, Batch_ID)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            msk_data['msk_name'], msk_data['create_date'], msk_data['count'],
            msk_data['spc_name'], msk_data['ref_f'], msk_data['power'],
            msk_data['power_r'], msk_data['ref_cl'], msk_data['batch_id']
        ))
        mysql_conn.commit()
        msk_id = cursor.lastrowid
        stats['msk_id_inserted'] = stats.get('msk_id_inserted', 0) + 1
        return msk_id
    finally:
        cursor.close()


def collect_item_runs_and_measurements(item_path, batch_uid, batch_id, msk_name, msk_id):
    """Читает запуски и измерения из item-файла SQLite (read-only).

    Возвращает (item_runs, measurements, ok). ok=False означает, что файл
    не удалось прочитать полностью (обычно файл заблокирован ПО станка) —
    он НЕ помечается обработанным и будет перечитан в следующем цикле,
    поэтому данные не теряются и не «зависают» до перезапуска.
    """
    item_runs = []
    measurements = []
    conn = None
    try:
        conn = open_sqlite_readonly(item_path)
        cursor = conn.cursor()
        cursor.execute("SELECT Serial FROM Item")
        item_row = cursor.fetchone()
        if not item_row:
            return item_runs, measurements, True
        serial = item_row['Serial']
        cursor.execute("SELECT * FROM ItemRun")
        run_rows = cursor.fetchall()
        for run in run_rows:
            if run['BatchUid'] == batch_uid:
                run_dict = dict(run)
                run_id = run_dict['Id']
                # Для таблицы item_run (без изменений)
                run_dict['RunId'] = run_dict.pop('Id')
                run_dict['msk_name'] = msk_name
                run_dict['batch_id'] = batch_id
                run_dict['msk_id'] = msk_id
                item_runs.append(run_dict)

                # Чтение измерений для этого запуска
                cursor.execute("SELECT * FROM Measurement WHERE RunId = ?", (run_id,))
                meas_rows = cursor.fetchall()
                for meas in meas_rows:
                    meas_dict = dict(meas)
                    if 'Id' in meas_dict:
                        del meas_dict['Id']
                    meas_dict['serial'] = serial
                    meas_dict['msk_name'] = msk_name
                    meas_dict['batch_id'] = batch_id
                    meas_dict['msk_id'] = msk_id
                    meas_dict['RunId'] = run_id

                    # Добавление полей из ItemRun
                    meas_dict['Position'] = run_dict.get('Position')
                    meas_dict['ThermalProfileId'] = run_dict.get('ThermalProfileId')
                    meas_dict['ThermalProfileName'] = run_dict.get('ThermalProfileName')
                    meas_dict['PalletName'] = run_dict.get('PalletName')
                    meas_dict['FileName'] = run_dict.get('FileName')
                    meas_dict['ReferenceFrequency'] = run_dict.get('ReferenceFrequency')

                    measurements.append(meas_dict)
        return item_runs, measurements, True
    except sqlite3.Error as e:
        # заблокирован станком / повреждён — перечитаем в следующем цикле
        logger.warning(f"Файл {item_path} не прочитан ({e}) — повтор в следующем цикле")
        return item_runs, measurements, False
    except Exception as e:
        logger.error(f"Ошибка при обработке файла {item_path}: {e}")
        return item_runs, measurements, False
    finally:
        if conn is not None:
            conn.close()


def insert_item_runs_batch(mysql_conn, item_runs, msk_stats):
    """Вставляет запуски пакетно (без commit — коммит выполняет вызывающий
    код один раз на каталог, что ускоряет цикл и снижает задержки)."""
    if not item_runs:
        return 0
    columns = ['RunId', 'msk_name', 'batch_id', 'msk_id', 'StartDate', 'StopDate', 'Duration',
               'State', 'ToleranceId', 'Tolerance', 'FileName', 'ReferenceFrequency', 'Mode',
               'ReferenceCL', 'Power', 'Resistance', 'ActiveNetwork', 'PL']
    placeholders = ', '.join(['%s'] * len(columns))
    columns_str = ', '.join(quote_ident(col) for col in columns)
    sql = f"INSERT IGNORE INTO tch2200_item_run ({columns_str}) VALUES ({placeholders})"
    values = [[run.get(col) for col in columns] for run in item_runs]
    cursor = mysql_conn.cursor()
    cursor.executemany(sql, values)
    inserted = cursor.rowcount
    cursor.close()
    msk_name = item_runs[0]['msk_name']
    if msk_name not in msk_stats:
        msk_stats[msk_name] = {'item_run': 0, 'measurements': 0}
    msk_stats[msk_name]['item_run'] += inserted
    return inserted


def _union_columns(measurements):
    """Объединённый список колонок всех измерений батча (порядок сохраняется).

    item.*.db разных версий ПО станции имеют разные наборы колонок;
    колонки только первого измерения приводили к KeyError (каталог падал
    каждый цикл) либо к тихой потере значений остальных файлов.
    """
    columns = []
    for m in measurements:
        for col in m.keys():
            if col not in columns:
                columns.append(col)
    return columns


def _column_samples(measurements, columns):
    """Первое не-None значение каждой колонки (для выбора типа ALTER)."""
    samples = {}
    for m in measurements:
        for col in columns:
            if col not in samples and m.get(col) is not None:
                samples[col] = m[col]
    return samples


def insert_measurements_batch(mysql_conn, measurements, msk_stats):
    """Вставляет измерения пакетно (без commit — коммит один на каталог).

    Колонки объединяются по ВСЕМ измерениям батча (см. _union_columns):
    item-файлы разных версий ПО станции в одной партии имеют разные
    наборы колонок. Имена экранируются бэктиками: в item.*.db встречаются
    имена с дефисами (C0-0, C0-0_UNIT...), без экранирования — ошибка
    1064. Недостающие в MySQL колонки (новые схемы станции) добавляются
    заранее; тип — по первому не-None значению батча (см. _column_samples).
    """
    if not measurements:
        return 0
    columns = _union_columns(measurements)
    samples = _column_samples(measurements, columns)
    ensure_measurement_columns(
        mysql_conn,
        [(col, samples.get(col)) for col in columns])
    placeholders = ', '.join(['%s'] * len(columns))
    columns_str = ', '.join(quote_ident(col) for col in columns)
    sql = f"INSERT IGNORE INTO tch2200_measurement_data ({columns_str}) VALUES ({placeholders})"
    cursor = mysql_conn.cursor()
    values = [tuple(m.get(col) for col in columns) for m in measurements]
    cursor.executemany(sql, values)
    inserted = cursor.rowcount
    cursor.close()
    msk_name = measurements[0]['msk_name']
    if msk_name not in msk_stats:
        msk_stats[msk_name] = {'item_run': 0, 'measurements': 0}
    msk_stats[msk_name]['measurements'] += inserted
    return inserted


# ---------- Функции для работы с files и saunders ----------
def backfill_measurement_file_id(mysql_conn, file_id, msk_name, run_id):
    """Проставляет File_ID в уже записанные измерения запуска.

    Измерения, перенесённые до появления простановки File_ID, остаются
    с NULL: читатели (DashBoard), сопоставляющие измерения с файлом по
    File_ID, их не видят. UPDATE ограничен ключом запуска (msk_name+RunId,
    префикс PK) и заполняет только NULL — идемпотентен и дёшев при повторе.
    """
    cursor = mysql_conn.cursor()
    try:
        cursor.execute(
            "UPDATE tch2200_measurement_data SET File_ID = %s "
            "WHERE msk_name = %s AND RunId = %s AND File_ID IS NULL",
            (file_id, msk_name, run_id))
        updated = cursor.rowcount
        if updated:
            logger.info(f"File_ID={file_id} проставлен {updated} измерениям "
                        f"(msk={msk_name}, RunId={run_id})")
    finally:
        cursor.close()


def file_exists(mysql_conn, name, program_id):
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT ID FROM files WHERE Name = %s AND ProgramID = %s", (name, program_id))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


def saunders_exists(mysql_conn, file_id):
    """Есть ли связанная запись saunders для файла (по File_ID).

    Используется при восстановлении: если files уже вставлена, а
    saunders при сбое прошлого цикла — нет, запись создаётся заново,
    иначе file_exists навсегда маскирует пропуск.
    """
    cursor = mysql_conn.cursor()
    try:
        cursor.execute("SELECT N FROM saunders WHERE File_ID = %s", (file_id,))
        return cursor.fetchone() is not None
    finally:
        cursor.close()


def insert_file_record(mysql_conn, name, size, program_id, machine_type, chamber=None, archive=0):
    """Добавляет запись в files (без commit — коммит один на каталог)."""
    cursor = mysql_conn.cursor()
    sql = """INSERT INTO files (Name, Size, ProgramID, Time, Complete, WriteBD, MD5, Machine_Type, Chamber, Archive)
             VALUES (%s, %s, %s, NOW(), 1, 1, '', %s, %s, %s)"""
    cursor.execute(sql, (name, size, program_id, machine_type, chamber, archive))
    file_id = cursor.lastrowid
    cursor.close()
    return file_id


def insert_saunders_record(mysql_conn, filename, size, machine, date, file_id, archive=0):
    """Добавляет запись в saunders (без commit — коммит один на каталог)."""
    cursor = mysql_conn.cursor()
    sql = """INSERT INTO saunders (FileName, Size, Machine, Date, File_ID, Archive)
             VALUES (%s, %s, %s, %s, %s, %s)"""
    cursor.execute(sql, (filename, size, machine, date, file_id, archive))
    cursor.close()


def get_machine_ip_by_serial(mysql_conn, serial):
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT IP FROM machines WHERE Serial_N = %s", (serial,))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


# -----------------------------------------------------------------


def run_migration(mysql_conn, root_path, options_id, machine_id, machine_ip, file_state=None):
    """Сканирует каталог данных и переносит измерения в MySQL.

    file_state — кэш обработанных файлов (путь -> [mtime, size, 'ok']);
    если задан, каждый цикл перечитываются только новые/изменённые
    item.*.db, что устраняет рост задержек записи с ростом объёма данных.

    Статистика каталога вливается в общую ТОЛЬКО после его успешного
    завершения: при обрыве MySQL и повторе каталога числа больше не
    задваиваются. Ошибка в одном каталоге не прерывает скан: каталог
    пропускается, при обрыве MySQL выполняется переподключение и повтор
    каталога.
    """
    global_stats = {'msk_id_inserted': 0, 'files_inserted': 0, 'saunders_inserted': 0,
                    'skipped_files': 0}
    msk_stats = {}

    if not os.path.isdir(root_path):
        logger.warning(f"Каталог с данными не найден: {root_path}")
        return global_stats, msk_stats

    for item in os.listdir(root_path):
        dir_path = os.path.join(root_path, item)
        if not os.path.isdir(dir_path):
            continue

        try:
            dir_global, dir_msk = _process_msk_directory(
                mysql_conn, dir_path, item, options_id,
                machine_id, machine_ip, file_state)
        except MySQLError as e:
            # обрыв соединения посреди каталога: переподключение и повтор;
            # статистика прерванной попытки отбрасывается — успешный
            # повтор посчитает её заново (двойной учёт устранён)
            logger.warning(f"Ошибка MySQL в каталоге {item}: {e}; переподключение...")
            try:
                mysql_conn.rollback()
                mysql_conn.reconnect()
            except Exception:  # noqa: BLE001
                logger.error("Не удалось переподключиться, цикл прерван")
                raise
            dir_global, dir_msk = _process_msk_directory(
                mysql_conn, dir_path, item, options_id,
                machine_id, machine_ip, file_state)
        except Exception as e:  # noqa: BLE001
            # прочие ошибки каталога не должны останавливать весь скан
            logger.error(f"Ошибка обработки каталога {item}: {e}")
            try:
                mysql_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            continue

        _merge_dir_stats(global_stats, msk_stats, dir_global, dir_msk)

    return global_stats, msk_stats


def _merge_dir_stats(global_stats, msk_stats, dir_global, dir_msk):
    """Вливает статистику успешно обработанного каталога в общую."""
    for key, value in dir_global.items():
        global_stats[key] = global_stats.get(key, 0) + value
    for msk, data in dir_msk.items():
        agg = msk_stats.setdefault(
            msk, {'item_run': 0, 'measurements': 0, 'files': 0, 'saunders': 0})
        for key, value in data.items():
            agg[key] = agg.get(key, 0) + value


def _process_msk_directory(mysql_conn, dir_path, item, options_id, machine_id,
                           machine_ip, file_state):
    """Обрабатывает один каталог МСК (один commit на каталог).

    Возвращает (dir_global, dir_msk) — статистику каталога; run_migration
    вливает её в общую только после успешного завершения. Файлы item.*.db
    помечаются 'ok' в file_state ТОЛЬКО после успешного commit: при сбое
    вставок файл остаётся непомеченным и перечитывается в следующем
    цикле (INSERT IGNORE исключает дубли) — данные не теряются даже при
    повторе каталога после переподключения MyISAM-«отката».
    """
    dir_global = {'msk_id_inserted': 0, 'files_inserted': 0,
                  'saunders_inserted': 0, 'skipped_files': 0}
    dir_msk = {}

    parsed = parse_dirname(item)
    if not parsed:
        return dir_global, dir_msk

    number, date_str, msk_name = parsed
    batch_id = int(number)

    batch_file = os.path.join(dir_path, f"batch.{number}.config.db")
    if not os.path.isfile(batch_file):
        return dir_global, dir_msk

    batch_info = get_batch_info(batch_file)
    if not batch_info:
        return dir_global, dir_msk

    batch_uid = batch_info['Uid']
    spc_name = batch_info.get('FileName', '')
    ref_f = batch_info.get('ReferenceFrequency')
    power = batch_info.get('Power')
    ref_cl = batch_info.get('ReferenceCL')
    power_r = batch_info.get('Resistance')

    item_count = count_item_files(dir_path)

    msk_data = {
        'msk_name': msk_name,
        'create_date': date_str,
        'count': item_count,
        'spc_name': spc_name,
        'ref_f': ref_f,
        'power': power,
        'power_r': power_r,
        'ref_cl': ref_cl,
        'batch_id': batch_id
    }

    msk_id = get_or_create_msk_id(mysql_conn, msk_name, date_str, batch_id,
                                  msk_data, dir_global)

    all_item_runs = []
    all_measurements = []
    synced_keys = []   # (ключ, сигнатура) — 'ok' ставится после commit
    item_files = sorted(glob.glob(os.path.join(dir_path, "item.*.db")))

    for item_file in item_files:
        # кэш: неизменённые файлы не перечитываем (устранение задержек)
        key = None
        sig = None
        if file_state is not None:
            try:
                sig = file_signature(item_file)
            except OSError:
                continue
            key = os.path.abspath(item_file)
            prev = file_state.get(key)
            if prev and prev[:2] == sig and prev[-1] == 'ok':
                dir_global['skipped_files'] += 1
                continue
        runs, meas, ok = collect_item_runs_and_measurements(
            item_file, batch_uid, batch_id, msk_name, msk_id)
        if not ok:
            continue  # заблокирован/ошибка — перечитаем в следующем цикле
        all_item_runs.extend(runs)
        all_measurements.extend(meas)
        if file_state is not None:
            synced_keys.append((key, sig))

    if not all_item_runs and not all_measurements:
        # данных нет: файлы прочитаны полностью, вставок не было —
        # помечаем сразу (терять нечего), каталог закончен
        if file_state is not None:
            for key, sig in synced_keys:
                file_state[key] = list(sig) + ['ok']
        return dir_global, dir_msk

    # Подсчёт количества измерений на RunId
    run_measurements_count = Counter(meas['RunId'] for meas in all_measurements)

    unique_runs = {run['RunId']: run for run in all_item_runs}.values()
    if unique_runs:
        inserted_runs = insert_item_runs_batch(mysql_conn, list(unique_runs), dir_msk)
        dir_global['item_run'] = dir_global.get('item_run', 0) + inserted_runs

        # Создание записей в files и saunders для каждого уникального запуска
        run_file_ids = {}
        for run in unique_runs:
            run_id = run['RunId']
            size = run_measurements_count.get(run_id, 0)
            if size == 0:
                continue  # нет измерений – пропускаем
            # Формируем имя файла: МСК_номерЗапуска.db
            name = f"{msk_name}_{run_id}.db"
            existing_file_id = file_exists(mysql_conn, name, options_id)
            if existing_file_id:
                run_file_ids[run_id] = existing_file_id
                # files уже есть, а связанная запись saunders могла не
                # вставиться при сбое прошлого цикла (вставки не
                # идемпотентны) — восстанавливаем, иначе она потеряна
                # навсегда: file_exists маскирует пропуск
                if not saunders_exists(mysql_conn, existing_file_id):
                    current_date = datetime.datetime.now().strftime("%d.%m.%y %H:%M")
                    insert_saunders_record(mysql_conn, name, size, machine_ip,
                                           current_date, existing_file_id)
                    dir_global['saunders_inserted'] += 1
                    agg = dir_msk.setdefault(msk_name, {'item_run': 0, 'measurements': 0,
                                                        'files': 0, 'saunders': 0})
                    agg['saunders'] = agg.get('saunders', 0) + 1
                continue
            # Вставка в files
            file_id = insert_file_record(mysql_conn, name, size, options_id, machine_id)
            run_file_ids[run_id] = file_id
            dir_global['files_inserted'] += 1
            # Вставка в saunders с текущей датой и временем
            current_date = datetime.datetime.now().strftime("%d.%m.%y %H:%M")
            insert_saunders_record(mysql_conn, name, size, machine_ip, current_date, file_id)
            dir_global['saunders_inserted'] += 1
            # Обновление статистики по МСК
            agg = dir_msk.setdefault(msk_name, {'item_run': 0, 'measurements': 0,
                                                'files': 0, 'saunders': 0})
            agg['files'] = agg.get('files', 0) + 1
            agg['saunders'] = agg.get('saunders', 0) + 1

    if all_measurements:
        # Проставляем File_ID новым измерениям: sync переносит измерения без
        # привязки к files, а читатели (DashBoard) сопоставляют измерения с
        # файлом по File_ID (запись files создаётся для имени
        # msk_name_RunId.db этого же запуска)
        for meas in all_measurements:
            file_id = run_file_ids.get(meas.get('RunId'))
            if file_id is not None:
                meas['File_ID'] = file_id
        for i in range(0, len(all_measurements), BATCH_SIZE):
            batch_meas = all_measurements[i:i+BATCH_SIZE]
            inserted_meas = insert_measurements_batch(mysql_conn, batch_meas, dir_msk)
            dir_global['measurements'] = dir_global.get('measurements', 0) + inserted_meas
        # Измерения, записанные прежними циклами (до простановки File_ID) —
        # заполняем NULL-значения для запусков этого каталога
        for run_id, file_id in run_file_ids.items():
            backfill_measurement_file_id(mysql_conn, file_id, msk_name, run_id)

    # один commit на каталог вместо commit на каждую запись
    mysql_conn.commit()

    # 'ok' ставится только после успешного commit: сбой вставок оставит
    # файлы непомеченными — следующий цикл перенесёт их заново, данные
    # не теряются даже при «откате» по каталогам MyISAM
    if file_state is not None:
        for key, sig in synced_keys:
            file_state[key] = list(sig) + ['ok']
    return dir_global, dir_msk


def log_sync(mysql_conn, options_id, m_type, message, ip):
    cursor = None
    try:
        cursor = mysql_conn.cursor()
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO sync_log (Type, Program_ID, Message, Date, IP)
            VALUES (%s, %s, %s, %s, %s)
        """, (str(m_type), options_id, message[:250], now, ip))
        mysql_conn.commit()
    except Exception as e:
        logger.error(f"Ошибка записи в sync_log: {e}")
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:  # noqa: BLE001
                pass


def progress_bar(duration, message="Ожидание"):
    step_time = duration / PROGRESS_BAR_LENGTH
    try:
        for i in range(PROGRESS_BAR_LENGTH):
            time.sleep(step_time)
            filled = '█' * (i + 1)
            empty = '░' * (PROGRESS_BAR_LENGTH - i - 1)
            print(f'\r{message} [{filled}{empty}] {int((i+1)/PROGRESS_BAR_LENGTH*100)}%', end='', flush=True)
        return True
    except KeyboardInterrupt:
        print("\n⏸ Ожидание прервано.")
        return False


def clear_current_line():
    print('\r' + ' ' * 80 + '\r', end='', flush=True)



def get_machine_id_by_serial(mysql_conn, serial):
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT ID FROM machines WHERE Serial_N = %s", (serial,))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


def _run_retention_cleanup(config, settings, file_state, state_file,
                           root_path, mail, cleanup_state) -> None:
    """Очистка SQLite-данных старше cleanup_retention_days (консольный режим).

    Выполняется не чаще cleanup_interval_hours часов; работает по тому же
    кэшу file_state, что и синхронизация: удаляются только полностью
    синхронизированные файлы. Результат отправляется в почтовый лог.
    """
    if not get_bool(config, "cleanup_enabled", True):
        return
    interval_h = max(1, get_int(config, "cleanup_interval_hours", 24) or 24)
    if time.monotonic() - cleanup_state["last"] < interval_h * 3600:
        return
    cleanup_state["last"] = time.monotonic()  # отсчёт от попытки
    stats = cleanup_sqlite(
        root_path, file_state,
        retention_days=max(1, get_int(config, "cleanup_retention_days", 15) or 15),
        remove_empty_dirs=get_bool(config, "cleanup_remove_empty_dirs", True),
        vacuum=get_bool(config, "cleanup_vacuum", False),
        sqlite_timeout=get_int(config, "sqlite_timeout", 3) or 3)
    save_file_state(state_file, file_state)
    logger.info(f"Очистка SQLite завершена: {stats_summary(stats)}")
    if mail is not None:
        if stats.get("errors"):
            mail.error("Очистка SQLite: ошибки", cleanup_details(stats))
        elif stats.get("locked_files"):
            mail.warning("Очистка SQLite: файлы заняты ПО станка",
                         cleanup_details(stats))
        if (stats.get("measurements_deleted") or stats.get("runs_deleted")
                or stats.get("dirs_removed")):
            mail.info("Очистка SQLite выполнена", cleanup_details(stats))


def main():
    config = read_or_create_settings('settings.cfg')
    sql_config = {k: config[k] for k in ['host', 'user', 'password', 'database', 'charset']}
    # порт MySQL из settings.cfg (по умолчанию 3306)
    sql_config['port'] = get_int(config, 'port', 3306) or 3306
    serial = config['serial']

    # таймаут чтения SQLite и кэш обработанных файлов
    set_sqlite_timeout(config.get('sqlite_timeout', 3))
    state_file = str(config.get('sync_state_file', 'sync_state.json')).strip() or 'sync_state.json'

    # почтовый лог: app_log/app_warning/app_error + пересылка WARNING/ERROR
    # (INFO-письма — только явные вызовы mail.info, см. MailLoggingHandler)
    mail = init_mail_logger(config)
    if mail is not None:
        logging.getLogger().addHandler(MailLoggingHandler(mail, level=logging.WARNING))
    # SQL-запросы в консоль до выполнения (диагностика «зависших» запросов)
    set_sql_log(get_bool(config, 'sql_log_enabled', True))

    try:
        mysql_conn = sql_logging.wrap_connection(mysql.connector.connect(**sql_config))
        logger.info("Соединение с MySQL установлено.")
    except MySQLError as e:
        logger.error(f"Не удалось подключиться к MySQL: {e}")
        return

    try:

        settings = load_settings(mysql_conn, serial)


        root_path = str(settings.get('RunFileDirectory') or '').strip()


        if not root_path:
            # локальное зеркало из settings.cfg (вкладка «Настройки» веба)
            root_path = str(config.get('run_file_directory') or '').strip()
        if not root_path:
            root_path = config.get('data_path', r"E:\ТЧХ2200")
            logger.info(f"Директория с данными (по умолчанию/из конфига): {root_path}")
        else:
            logger.info(f"Директория с данными взята из настроек: {root_path}")

        # папка конфигурации: локальное зеркало, если в БД не задана
        if not str(settings.get('OptionsFileDirectory') or '').strip():
            settings['OptionsFileDirectory'] = str(config.get('options_file_directory') or '')

        machine_id = get_machine_id_by_serial(mysql_conn, serial)
        if machine_id is None:
            logger.warning(f"Машина с серийным номером {serial} не найдена в таблице machines. Будет использован ID=0")
            machine_id = 0

        sleep_time = int(settings.get('Time', 60))
        logger.info(f"Интервал проверки: {sleep_time} сек.")
        options_id = settings['_options_id']
        ip = settings['_ip']
        cursor = mysql_conn.cursor()
        cursor.execute("SELECT Type FROM program_options_id WHERE ID = %s", (options_id,))
        row = cursor.fetchone()
        m_type = row[0] if row else 0
        cursor.close()

        # Получаем IP станка из таблицы machines по серийному номеру
        machine_ip = get_machine_ip_by_serial(mysql_conn, serial)
        if not machine_ip:
            machine_ip = ip  # fallback на локальный IP
            logger.warning(f"IP машины по серийному номеру {serial} не найден, использую локальный IP {machine_ip}")

    except Exception as e:
        logger.error(f"Ошибка при загрузке настроек: {e}")
        mysql_conn.close()
        return

    create_mysql_tables_if_not_exist(
        mysql_conn, migrate_pk=get_bool(config, "migrate_measurement_pk", False))
    # Создание таблиц конфигурации
    create_config_tables(mysql_conn, serial)
    print("🚀 Старт сканирования")
    _cleanup_state = {"last": 0.0}  # время последней попытки очистки SQLite
    file_state = {}
    if mail is not None:
        mail.info("Запуск синхронизации",
                  f"Серийный номер: {serial}\n"
                  f"Каталог данных: {root_path}\n"
                  f"Интервал проверки: {sleep_time} сек.\n"
                  f"IP: {ip}")

    try:
        while True:
            try:
                if not mysql_conn.is_connected():
                    logger.warning("Соединение с MySQL потеряно. Переподключение...")
                    mysql_conn.reconnect()
                file_state = load_file_state(state_file)
                # ВНИМАНИЕ: 4-й аргумент — machine_id (раньше при переподключении
                # ошибочно передавался m_type — исправлено)
                global_stats, msk_stats = run_migration(mysql_conn, root_path, options_id, machine_id, machine_ip,
                                                        file_state=file_state)
                save_file_state(state_file, file_state)
            except MySQLError as e:
                logger.error(f"Ошибка MySQL: {e}. Попытка переподключения...")
                try:
                    mysql_conn.reconnect()
                    file_state = load_file_state(state_file)
                    global_stats, msk_stats = run_migration(mysql_conn, root_path, options_id, machine_id, machine_ip,
                                                            file_state=file_state)
                    save_file_state(state_file, file_state)
                except Exception:
                    logger.error("Не удалось переподключиться.")
                    global_stats, msk_stats = {}, {}
            except Exception as e:
                logger.error(f"Неожиданная ошибка: {e}")
                global_stats, msk_stats = {}, {}
            # Синхронизация конфигурационных таблиц
            try:
                sync_config_from_sqlite(mysql_conn, settings, serial)
            except Exception as e:
                logger.error(f"Ошибка синхронизации конфигурации: {e}")

            # Очистка SQLite-данных старше cleanup_retention_days
            # (по умолчанию 15 дней, раз в cleanup_interval_hours часов)
            try:
                _run_retention_cleanup(config, settings, file_state, state_file,
                                       root_path, mail, _cleanup_state)
            except Exception as e:
                logger.error(f"Ошибка очистки SQLite: {e}")

            total_added = sum(v for k, v in global_stats.items() if k != 'skipped_files')

            if total_added > 0:
                # Подготовка данных для таблицы
                table_data = []
                for msk, data in msk_stats.items():
                    table_data.append([msk, data.get('measurements', 0), data.get('item_run', 0)])
                table_data.sort(key=lambda x: x[0])
                table_text = tabulate(table_data,
                                      headers=["МСК", "Измерений", "Резонаторов (шт)"],
                                      tablefmt="grid")
                print("\n" + table_text)
                # Общее сообщение (включая files и saunders)
                msg_parts = []
                if global_stats.get('msk_id_inserted'):
                    msg_parts.append(f"msk_id: {global_stats['msk_id_inserted']}")
                if global_stats.get('item_run'):
                    msg_parts.append(f"item_run: {global_stats['item_run']}")
                if global_stats.get('measurements'):
                    msg_parts.append(f"измерений: {global_stats['measurements']}")
                if global_stats.get('files_inserted'):
                    msg_parts.append(f"files: {global_stats['files_inserted']}")
                if global_stats.get('saunders_inserted'):
                    msg_parts.append(f"saunders: {global_stats['saunders_inserted']}")
                result_msg = "Добавлено: " + ", ".join(msg_parts)
                print(result_msg)
                log_sync(mysql_conn, options_id, m_type, result_msg, ip)
                # уведомление о новых данных -> app_log
                if mail is not None:
                    mail.notify_new_data(result_msg, table_text)
                print()

            completed = progress_bar(sleep_time, f"Ожидание {sleep_time}с до следующей проверки")
            if not completed:
                break

            clear_current_line()

            if total_added > 0:
                print()

    except KeyboardInterrupt:
        print("\n🛑 Скрипт остановлен пользователем.")
        if mail is not None:
            mail.info("Остановка синхронизации", "Консольная синхронизация остановлена пользователем.")
    finally:
        if mail is not None:
            mail.stop()
        if mysql_conn.is_connected():
            mysql_conn.close()
            logger.info("Соединение с MySQL закрыто.")


if __name__ == "__main__":
    main()
