import os
import re
import glob
import sqlite3
import logging
import time
import datetime
import mysql.connector
from mysql.connector import Error as MySQLError
from tabulate import tabulate
from collections import Counter
from config_loader import read_or_create_settings, load_settings
from sync_config import create_config_tables, sync_config_from_sqlite

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

BATCH_SIZE = 1000
PROGRESS_BAR_LENGTH = 20

# Исправленное регулярное выражение
DIRNAME_PATTERN = re.compile(r'^(\d+)\s+(\d{4}_\d{2}_\d{2})\s+(.+)$')


def column_exists(cursor, table, column):
    cursor.execute(f"SHOW COLUMNS FROM {table} LIKE %s", (column,))
    return cursor.fetchone() is not None


def create_mysql_tables_if_not_exist(mysql_conn):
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
                        PRIMARY KEY (msk_name, batch_id, RunId, TimeStamp)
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
            'ReferenceFrequency': 'DOUBLE'
        }
        for col_name, col_type in new_columns.items():
            if not column_exists(cursor, 'tch2200_measurement_data', col_name):
                cursor.execute(f"ALTER TABLE tch2200_measurement_data ADD COLUMN {col_name} {col_type}")
                logger.info(f"Добавлена колонка {col_name} в tch2200_measurement_data")

        mysql_conn.commit()
        logger.info("Таблицы MySQL проверены/созданы.")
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
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT Uid, FileName, ReferenceFrequency, Power, ReferenceCL, Resistance
        FROM Batch
    """)
    row = cursor.fetchone()
    conn.close()
    if row:
        return dict(row)
    return None


def count_item_files(dir_path):
    return len(glob.glob(os.path.join(dir_path, "item.*.db")))


def get_or_create_msk_id(mysql_conn, msk_name, create_date, batch_id, msk_data, stats):
    cursor = mysql_conn.cursor()
    cursor.execute(
        "SELECT ID FROM tch2200_msk_id WHERE MSK_NAME = %s AND Create_Date = %s AND Batch_ID = %s",
        (msk_name, create_date, batch_id)
    )
    row = cursor.fetchone()
    if row:
        cursor.close()
        return row[0]
    else:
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
        cursor.close()
        stats['msk_id_inserted'] += 1
        return msk_id


def collect_item_runs_and_measurements(item_path, batch_uid, batch_id, msk_name, msk_id):
    item_runs = []
    measurements = []
    try:
        conn = sqlite3.connect(item_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT Serial FROM Item")
        item_row = cursor.fetchone()
        if not item_row:
            conn.close()
            return [], []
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
        conn.close()
    except Exception as e:
        logger.error(f"Ошибка при обработке файла {item_path}: {e}")
    return item_runs, measurements

def collect_item_runs_and_measurements_1(item_path, batch_uid, batch_id, msk_name, msk_id):
    item_runs = []
    measurements = []
    try:
        conn = sqlite3.connect(item_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT Serial FROM Item")
        item_row = cursor.fetchone()
        if not item_row:
            conn.close()
            return [], []
        serial = item_row['Serial']
        cursor.execute("SELECT * FROM ItemRun")
        run_rows = cursor.fetchall()
        for run in run_rows:
            if run['BatchUid'] == batch_uid:
                run_dict = dict(run)
                run_id = run_dict['Id']
                run_dict['RunId'] = run_dict.pop('Id')
                run_dict['msk_name'] = msk_name
                run_dict['batch_id'] = batch_id
                run_dict['msk_id'] = msk_id
                item_runs.append(run_dict)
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
                    measurements.append(meas_dict)
        conn.close()
    except Exception as e:
        logger.error(f"Ошибка при обработке файла {item_path}: {e}")
    return item_runs, measurements


def insert_item_runs_batch(mysql_conn, item_runs, msk_stats):
    if not item_runs:
        return 0
    columns = ['RunId', 'msk_name', 'batch_id', 'msk_id', 'StartDate', 'StopDate', 'Duration',
               'State', 'ToleranceId', 'Tolerance', 'FileName', 'ReferenceFrequency', 'Mode',
               'ReferenceCL', 'Power', 'Resistance', 'ActiveNetwork', 'PL']
    placeholders = ', '.join(['%s'] * len(columns))
    columns_str = ', '.join(columns)
    sql = f"INSERT IGNORE INTO tch2200_item_run ({columns_str}) VALUES ({placeholders})"
    values = [[run.get(col) for col in columns] for run in item_runs]
    cursor = mysql_conn.cursor()
    cursor.executemany(sql, values)
    mysql_conn.commit()
    inserted = cursor.rowcount
    cursor.close()
    msk_name = item_runs[0]['msk_name']
    if msk_name not in msk_stats:
        msk_stats[msk_name] = {'item_run': 0, 'measurements': 0}
    msk_stats[msk_name]['item_run'] += inserted
    return inserted


def insert_measurements_batch(mysql_conn, measurements, msk_stats):
    if not measurements:
        return 0
    columns = list(measurements[0].keys())
    placeholders = ', '.join(['%s'] * len(columns))
    columns_str = ', '.join(columns)
    sql = f"INSERT IGNORE INTO tch2200_measurement_data ({columns_str}) VALUES ({placeholders})"
    cursor = mysql_conn.cursor()
    values = [tuple(m[col] for col in columns) for m in measurements]
    cursor.executemany(sql, values)
    mysql_conn.commit()
    inserted = cursor.rowcount
    cursor.close()
    msk_name = measurements[0]['msk_name']
    if msk_name not in msk_stats:
        msk_stats[msk_name] = {'item_run': 0, 'measurements': 0}
    msk_stats[msk_name]['measurements'] += inserted
    return inserted


# ---------- Функции для работы с files и saunders ----------
def file_exists(mysql_conn, name, program_id):
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT ID FROM files WHERE Name = %s AND ProgramID = %s", (name, program_id))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


def insert_file_record(mysql_conn, name, size, program_id, machine_type, chamber=None, archive=0):
    cursor = mysql_conn.cursor()
    sql = """INSERT INTO files (Name, Size, ProgramID, Time, Complete, WriteBD, MD5, Machine_Type, Chamber, Archive)
             VALUES (%s, %s, %s, NOW(), 1, 1, '', %s, %s, %s)"""
    cursor.execute(sql, (name, size, program_id, machine_type, chamber, archive))
    file_id = cursor.lastrowid
    mysql_conn.commit()
    cursor.close()
    return file_id


def insert_saunders_record(mysql_conn, filename, size, machine, date, file_id, archive=0):
    cursor = mysql_conn.cursor()
    sql = """INSERT INTO saunders (FileName, Size, Machine, Date, File_ID, Archive)
             VALUES (%s, %s, %s, %s, %s, %s)"""
    cursor.execute(sql, (filename, size, machine, date, file_id, archive))
    mysql_conn.commit()
    cursor.close()


def get_machine_ip_by_serial(mysql_conn, serial):
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT IP FROM machines WHERE Serial_N = %s", (serial,))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None
# -----------------------------------------------------------------


def run_migration(mysql_conn, root_path, options_id, machine_id, machine_ip):
    global_stats = {'msk_id_inserted': 0, 'files_inserted': 0, 'saunders_inserted': 0}
    msk_stats = {}

    for item in os.listdir(root_path):
        dir_path = os.path.join(root_path, item)
        if not os.path.isdir(dir_path):
            continue

        parsed = parse_dirname(item)
        if not parsed:
            continue

        number, date_str, msk_name = parsed
        batch_id = int(number)

        batch_file = os.path.join(dir_path, f"batch.{number}.config.db")
        if not os.path.isfile(batch_file):
            continue

        batch_info = get_batch_info(batch_file)
        if not batch_info:
            continue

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

        msk_id = get_or_create_msk_id(mysql_conn, msk_name, date_str, batch_id, msk_data, global_stats)

        all_item_runs = []
        all_measurements = []
        item_files = glob.glob(os.path.join(dir_path, "item.*.db"))

        for item_file in item_files:
            runs, meas = collect_item_runs_and_measurements(item_file, batch_uid, batch_id, msk_name, msk_id)
            all_item_runs.extend(runs)
            all_measurements.extend(meas)

        # Подсчёт количества измерений на RunId
        run_measurements_count = Counter(meas['RunId'] for meas in all_measurements)

        unique_runs = {run['RunId']: run for run in all_item_runs}.values()
        if unique_runs:
            inserted_runs = insert_item_runs_batch(mysql_conn, list(unique_runs), msk_stats)
            global_stats['item_run'] = global_stats.get('item_run', 0) + inserted_runs

            # Создание записей в files и saunders для каждого уникального запуска
            for run in unique_runs:
                run_id = run['RunId']
                size = run_measurements_count.get(run_id, 0)
                if size == 0:
                    continue  # нет измерений – пропускаем
                # Формируем имя файла: МСК_номерЗапуска.db
                name = f"{msk_name}_{run_id}.db"
                existing_file_id = file_exists(mysql_conn, name, options_id)
                if not existing_file_id:
                    # Вставка в files
                    file_id = insert_file_record(mysql_conn, name, size, options_id, machine_id)
                    global_stats['files_inserted'] += 1
                    # Вставка в saunders с текущей датой и временем
                    current_date = datetime.datetime.now().strftime("%d.%m.%y %H:%M")
                    insert_saunders_record(mysql_conn, name, size, machine_ip, current_date, file_id)
                    global_stats['saunders_inserted'] += 1
                    # Обновление статистики по МСК
                    if msk_name not in msk_stats:
                        msk_stats[msk_name] = {'item_run': 0, 'measurements': 0, 'files': 0, 'saunders': 0}
                    msk_stats[msk_name]['files'] = msk_stats[msk_name].get('files', 0) + 1
                    msk_stats[msk_name]['saunders'] = msk_stats[msk_name].get('saunders', 0) + 1

        if all_measurements:
            for i in range(0, len(all_measurements), BATCH_SIZE):
                batch_meas = all_measurements[i:i+BATCH_SIZE]
                inserted_meas = insert_measurements_batch(mysql_conn, batch_meas, msk_stats)
                global_stats['measurements'] = global_stats.get('measurements', 0) + inserted_meas

    return global_stats, msk_stats


def log_sync(mysql_conn, options_id, m_type, message, ip):
    try:
        cursor = mysql_conn.cursor()
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO sync_log (Type, Program_ID, Message, Date, IP)
            VALUES (%s, %s, %s, %s, %s)
        """, (str(m_type), options_id, message[:250], now, ip))
        mysql_conn.commit()
        cursor.close()
    except Exception as e:
        logger.error(f"Ошибка записи в sync_log: {e}")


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


def main():
    config = read_or_create_settings('settings.cfg')
    sql_config = {k: config[k] for k in ['host', 'user', 'password', 'database', 'charset']}
    serial = config['serial']



    try:
        mysql_conn = mysql.connector.connect(**sql_config)
        logger.info("Соединение с MySQL установлено.")
    except MySQLError as e:
        logger.error(f"Не удалось подключиться к MySQL: {e}")
        return

    try:

        settings = load_settings(mysql_conn, serial)


        root_path = settings.get('RunFileDirectory')


        if not root_path:
            root_path = config.get('data_path', r"E:\ТЧХ2200")
            logger.info(f"Директория с данными (по умолчанию/из конфига): {root_path}")
        else:
            logger.info(f"Директория с данными взята из настроек: {root_path}")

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

    create_mysql_tables_if_not_exist(mysql_conn)
    # Создание таблиц конфигурации
    create_config_tables(mysql_conn, serial)
    print("🚀 Старт сканирования")

    try:
        while True:
            try:
                if not mysql_conn.is_connected():
                    logger.warning("Соединение с MySQL потеряно. Переподключение...")
                    mysql_conn.reconnect()
                #global_stats, msk_stats = run_migration(mysql_conn, root_path, options_id, m_type, machine_ip)
                global_stats, msk_stats = run_migration(mysql_conn, root_path, options_id, machine_id, machine_ip)
            except MySQLError as e:
                logger.error(f"Ошибка MySQL: {e}. Попытка переподключения...")
                try:
                    mysql_conn.reconnect()
                    global_stats, msk_stats = run_migration(mysql_conn, root_path, options_id, m_type, machine_ip)
                except:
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

            total_added = sum(global_stats.values())

            if total_added > 0:
                # Подготовка данных для таблицы
                table_data = []
                for msk, data in msk_stats.items():
                    table_data.append([msk, data.get('measurements', 0), data.get('item_run', 0)])
                table_data.sort(key=lambda x: x[0])
                print("\n" + tabulate(table_data,
                                      headers=["МСК", "Измерений", "Резонаторов (шт)"],
                                      tablefmt="grid"))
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
                print()

            completed = progress_bar(sleep_time, f"Ожидание {sleep_time}с до следующей проверки")
            if not completed:
                break

            clear_current_line()

            if total_added > 0:
                print()

    except KeyboardInterrupt:
        print("\n🛑 Скрипт остановлен пользователем.")
    finally:
        if mysql_conn.is_connected():
            mysql_conn.close()
            logger.info("Соединение с MySQL закрыто.")


if __name__ == "__main__":
    main()