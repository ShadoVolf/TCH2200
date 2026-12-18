import os
import glob
import sqlite3
import logging
import urllib.parse
from mysql.connector import Error as MySQLError

logger = logging.getLogger(__name__)

#: таймаут чтения конфигурационных SQLite-баз станка (сек)
SQLITE_TIMEOUT = 3.0


def quote_ident(name):
    """Экранирует имя колонки/таблицы для MySQL (бэктики).

    Имена колонок конфигурации задаются в коде и безопасны, но единообразное
    экранирование защищает от спецсимволов при будущих изменениях схем.
    """
    return '`' + str(name).replace('`', '``') + '`'


def _values_equal(a, b) -> bool:
    """Сравнение значений SQLite и MySQL с учётом типов.

    str(2) != str(2.0) ('2' vs '2.0'), поэтому сравнение строковых
    представлений порождало ложные расхождения и spurious-UPDATE всех
    таких строк в каждом цикле — постоянные блокировки записи
    конфиг-таблиц MyISAM, мешающие веб-SELECT'ам. None сравнивается
    только с None; числа — численно; прочее — по строкам.
    """
    if a is None or b is None:
        return a is None and b is None
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def create_config_tables(mysql_conn, machine_serial):
    """Создаёт таблицы конфигурации в MySQL, если они ещё не существуют.
       Все поля Id сделаны VARCHAR(50) для совместимости с текстовыми идентификаторами из SQLite."""
    cursor = mysql_conn.cursor()
    try:
        # Config
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_Config (
                machine_serial VARCHAR(50) NOT NULL,
                Id VARCHAR(50) NOT NULL,
                PalletId VARCHAR(50),
                ThermalProfileId VARCHAR(50),
                PalletCount INT,
                IsEnabled TINYINT(1),
                Mode VARCHAR(255),
                ReferenceCL DOUBLE,
                PL VARCHAR(255),
                UseReferenceCL TINYINT(1),
                UseMode TINYINT(1),
                CalibrationSet VARCHAR(255),
                PRIMARY KEY (machine_serial, Id)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # Pallet
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_Pallet (
                machine_serial VARCHAR(50) NOT NULL,
                Id VARCHAR(50) NOT NULL,
                Name VARCHAR(255),
                Speed DOUBLE,
                FirstPositionIndex INT,
                LastPositionIndex INT,
                FirstPositionAngle DOUBLE,
                LastPositionAngle DOUBLE,
                TotalPositions INT,
                UsablePositions INT,
                IsEnabled TINYINT(1),
                PRIMARY KEY (machine_serial, Id)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # Position (оригинальная колонка Serial сохранена)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_Position (
                machine_serial VARCHAR(50) NOT NULL,
                Id VARCHAR(50) NOT NULL,
                Serial VARCHAR(50),
                Batch INT,
                PRIMARY KEY (machine_serial, Id)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # ThermalProfile
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_ThermalProfile (
                machine_serial VARCHAR(50) NOT NULL,
                Id VARCHAR(50) NOT NULL,
                Name VARCHAR(255),
                Description VARCHAR(255),
                IsEnabled TINYINT(1),
                PRIMARY KEY (machine_serial, Id)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # ThermalProfileStep
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tch2200_ThermalProfileStep (
                machine_serial VARCHAR(50) NOT NULL,
                Id VARCHAR(50) NOT NULL,
                ThermalProfileId VARCHAR(50),
                Number INT,
                Temperature DOUBLE,
                SoakTime DOUBLE,
                TemperatureSpeed DOUBLE,
                PRIMARY KEY (machine_serial, Id)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        mysql_conn.commit()
        logger.info("Таблицы конфигурации MySQL проверены/созданы (Id как VARCHAR).")
    except MySQLError as e:
        logger.error(f"Ошибка при создании таблиц конфигурации MySQL: {e}")
        raise
    finally:
        cursor.close()

def get_sqlite_connection(db_path):
    """Подключается к SQLite базе read-only с коротким таймаутом.

    Конфигурационные базы станка читаются каждый цикл синхронизации:
    режим read-only не берёт блокировок записи и не тормозит ПО станка,
    а короткий таймаут не подвешивает цикл на занятом файле.
    """
    if not os.path.isfile(db_path):
        logger.warning(f"Файл SQLite не найден: {db_path}")
        return None
    try:
        path_uri = urllib.parse.quote(os.path.abspath(db_path).replace("\\", "/"))
        conn = sqlite3.connect(f"file:{path_uri}?mode=ro", uri=True,
                               timeout=SQLITE_TIMEOUT)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        logger.error(f"Ошибка подключения к SQLite {db_path}: {e}")
        return None

def sync_table_full(mysql_conn, sqlite_conn, table_name, machine_serial, columns):
    """
    Полная синхронизация таблицы из SQLite в MySQL.
    columns - список колонок (без Id и machine_serial).
    """
    # Чтение данных из SQLite
    try:
        sqlite_cursor = sqlite_conn.cursor()
        sqlite_cursor.execute(
            f"SELECT {quote_ident('Id')}, {', '.join(quote_ident(c) for c in columns)} FROM {quote_ident(table_name)}")
        sqlite_rows = sqlite_cursor.fetchall()
        sqlite_data = {str(row['Id']): dict(row) for row in sqlite_rows}  # ключ - строковый Id
    except sqlite3.OperationalError as e:
        # Если таблицы нет в SQLite, считаем, что данных нет (пустой словарь)
        logger.warning(f"Таблица {table_name} не существует в SQLite: {e}")
        sqlite_data = {}

    # Чтение данных из MySQL
    mysql_cursor = mysql_conn.cursor(dictionary=True)
    try:
        mysql_cursor.execute(
            f"SELECT {quote_ident('Id')}, {', '.join(quote_ident(c) for c in columns)} "
            f"FROM tch2200_{table_name} WHERE machine_serial = %s",
            (machine_serial,)
        )
        mysql_rows = mysql_cursor.fetchall()
        mysql_data = {str(row['Id']): row for row in mysql_rows}
    except MySQLError as e:
        logger.error(f"Ошибка чтения из MySQL таблицы tch2200_{table_name}: {e}")
        mysql_cursor.close()
        return
    mysql_cursor.close()

    # Подготовка операций
    insert_rows = []
    update_rows = []  # каждый элемент будет (set_values, id)
    delete_ids = []

    # Определяем множества ключей
    sqlite_ids = set(sqlite_data.keys())
    mysql_ids = set(mysql_data.keys())

    # Id для удаления: те, что есть в MySQL, но нет в SQLite
    delete_ids = list(mysql_ids - sqlite_ids)

    # Id для добавления и обновления
    for id_ in sqlite_ids:
        sqlite_row = sqlite_data[id_]
        if id_ not in mysql_data:
            # Добавление
            insert_rows.append([machine_serial, id_] + [sqlite_row[col] for col in columns])
        else:
            # Сравнение значений (без machine_serial и Id)
            mysql_row = mysql_data[id_]
            need_update = False
            for col in columns:
                # Сравнение с учётом типов (см. _values_equal): раньше
                # str(2) != str(2.0) порождало ложные UPDATE каждый цикл
                if not _values_equal(sqlite_row[col], mysql_row[col]):
                    need_update = True
                    break
            if need_update:
                # Для UPDATE нам нужны новые значения и идентификатор
                update_rows.append(([sqlite_row[col] for col in columns], id_))

    # Выполнение операций в транзакции
    try:
        # Удаление
        if delete_ids:
            delete_placeholders = ', '.join(['%s'] * len(delete_ids))
            mysql_cursor = mysql_conn.cursor()
            mysql_cursor.execute(
                f"DELETE FROM tch2200_{table_name} WHERE machine_serial = %s AND Id IN ({delete_placeholders})",
                (machine_serial, *delete_ids)
            )
            logger.info(f"Удалено {mysql_cursor.rowcount} записей из tch2200_{table_name} для machine_serial={machine_serial}")
            mysql_cursor.close()

        # Вставка
        if insert_rows:
            placeholders = ', '.join(['%s'] * (len(columns) + 2))
            columns_str = quote_ident('machine_serial') + ', ' + quote_ident('Id') + ', ' \
                + ', '.join(quote_ident(c) for c in columns)
            insert_sql = f"INSERT INTO tch2200_{table_name} ({columns_str}) VALUES ({placeholders})"
            mysql_cursor = mysql_conn.cursor()
            mysql_cursor.executemany(insert_sql, insert_rows)
            logger.info(f"Добавлено {mysql_cursor.rowcount} записей в tch2200_{table_name} для machine_serial={machine_serial}")
            mysql_cursor.close()

        # Обновление
        if update_rows:
            set_clause = ', '.join(f"{quote_ident(col)} = %s" for col in columns)
            update_sql = f"UPDATE tch2200_{table_name} SET {set_clause} WHERE machine_serial = %s AND Id = %s"
            mysql_cursor = mysql_conn.cursor()
            # Для каждого обновления передаём значения колонок + machine_serial + Id
            update_params = [tuple(vals + [machine_serial, id_]) for vals, id_ in update_rows]
            mysql_cursor.executemany(update_sql, update_params)
            logger.info(f"Обновлено {mysql_cursor.rowcount} записей в tch2200_{table_name} для machine_serial={machine_serial}")
            mysql_cursor.close()

        mysql_conn.commit()
    except MySQLError as e:
        logger.error(f"Ошибка при синхронизации таблицы tch2200_{table_name}: {e}")
        mysql_conn.rollback()

def sync_config_from_sqlite(mysql_conn, settings, machine_serial):
    """
    Основная функция синхронизации конфигурации.
    Ожидает, что в settings есть ключ 'OptionsFileDirectory' (путь к директории с SQLite).
    """
    options_dir = settings.get('OptionsFileDirectory')
    if not options_dir:
        logger.warning("OptionsFileDirectory не задан в настройках, пропускаем синхронизацию конфигурации")
        return

    # Определяем файл базы данных: либо явно заданный, либо первый попавшийся .db
    db_filename = settings.get('ConfigDBFile', 'config.db')
    db_path = os.path.join(options_dir, db_filename)
    if not os.path.isfile(db_path):
        db_files = glob.glob(os.path.join(options_dir, "*.db"))
        if db_files:
            db_path = db_files[0]
            logger.info(f"Найден файл SQLite: {db_path}")
        else:
            logger.warning(f"Не найден файл SQLite в {options_dir}")
            return

    sqlite_conn = get_sqlite_connection(db_path)
    if not sqlite_conn:
        return

    try:
        # Создаём таблицы в MySQL (если ещё нет)
        create_config_tables(mysql_conn, machine_serial)

        # Описание таблиц и их колонок (без Id)
        tables = {
            'Config': ['PalletId', 'ThermalProfileId', 'PalletCount', 'IsEnabled', 'Mode', 'ReferenceCL', 'PL', 'UseReferenceCL', 'UseMode', 'CalibrationSet'],
            'Pallet': ['Name', 'Speed', 'FirstPositionIndex', 'LastPositionIndex', 'FirstPositionAngle', 'LastPositionAngle', 'TotalPositions', 'UsablePositions', 'IsEnabled'],
            'Position': ['Serial', 'Batch'],
            'ThermalProfile': ['Name', 'Description', 'IsEnabled'],
            'ThermalProfileStep': ['ThermalProfileId', 'Number', 'Temperature', 'SoakTime', 'TemperatureSpeed']
        }

        for table, columns in tables.items():
            sync_table_full(mysql_conn, sqlite_conn, table, machine_serial, columns)

    finally:
        sqlite_conn.close()