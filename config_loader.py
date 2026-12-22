import os
import socket
import datetime
import logging
from typing import Dict, List, Optional, Any
import mysql.connector
from mysql.connector import Error as MySQLError
from tabulate import tabulate

logger = logging.getLogger(__name__)

# Значения по умолчанию для настроек
DEFAULT_CONFIG = {
    'host': 'MES1',
    'user': 'xampp',
    'password': '43FPa!29S8HQeAW',
    'database': 'coordinator',
    'charset': 'cp1251',
    'port': '3306',           # порт MySQL (по умолчанию стандартный)
    'serial': '004',
    # --- Веб-интерфейс (FastAPI) ---
    'web_enabled': '1',
    'web_host': '0.0.0.0',      # 0.0.0.0 = доступ из общей сети (LAN)
    'web_port': '8000',
    'web_db_connect_timeout': '10',  # сек. ожидания подключения к MySQL
    'web_lock_wait_timeout': '10',   # сек. ожидания блокировок таблиц в запросах
    'web_stats_timeout': '30',       # сек. лимит COUNT(*) «Обзора» (/api/stats, ~14 с)
    # --- Почтовый лог (P_Mail_Server_console) ---
    'mail_enabled': '1',
    'mail_host': '127.0.0.1',   # SMTP-сервер P_Mail_Server_console
    'mail_port': '8025',
    'mail_user': '',            # учётная запись для SMTP AUTH (если требуется)
    'mail_password': '',
    'mail_domain': 'example.local',
    'mail_from': 'tch2200',     # отправитель: tch2200@<mail_domain>
    'mail_timeout': '10',
    'mail_max_per_minute': '30',    # защита почтового сервера от шторма
    'mail_retry_cache': '100',      # писем, удерживаемых при сбоях SMTP
    'mail_retry_log_seconds': '300',  # период WARNING о недоступности SMTP
    'mail_info_enabled': '0',        # INFO-письма (по умолчанию только WARNING/ERROR)
    # --- SQL-лог в консоль (диагностика «зависших» запросов) ---
    'sql_log_enabled': '1',     # писать каждый SQL-запрос до выполнения
    # --- Авторизация (таблица пользователей MySQL, как в RoketBot) ---
    'auth_users_table': 'пользователи',
    'auth_roles_table': 'users_roles_id',
    'auth_admin_role': 'Администратор',
    'auth_operator_role': 'Оператор ПСИ',
    'auth_session_hours': '12',
    'auth_default_admin_password': 'admin',  # пароль admin при первом старте (сменить!)
    # --- Запись измерений ---
    'sqlite_timeout': '3',      # сек. ожидания блокировки SQLite (read-only)
    'sync_state_file': 'sync_state.json',
    # --- Папки синхронизации (локальное зеркало настроек из БД;
    # используется, когда в program_options_service параметр не задан) ---
    'run_file_directory': '',    # каталог данных партий (RunFileDirectory)
    'options_file_directory': '',  # каталог конфигурационной базы (OptionsFileDirectory)
    'setup_file_directory': '',   # каталог файлов настройки (SetupFileDirectory, страница «Файлы»)
    # --- Скриншоты экрана TCH2200 (screen_sync.py) ---
    'screenshot_enabled': '1',       # включить цикл скриншотов
    'screenshot_directory': '',       # папка истории скриншотов (ScreenShotDirectory; по умолчанию screenshots/TCH2200 — отдельно от W2200)
    'screenshot_interval_min': '5',  # период цикла (минуты; ScreenShotIntervalMin)
    'screenshot_temp_dt': '30',      # допуск |Set-Actual| в десятых °C (TCH2200TempDT; 30 = 3.0 °C)
    'screenshot_warn_time_min': '10',  # минут вне допуска до WARNING (TCH2200WarnTimeMin)
    'screenshot_error_time_min': '30',  # минут вне допуска до ERROR (TCH2200ErrorTimeMin)
    'screenshot_retention_days': '7',  # хранение скриншотов и строк статуса (дней; ScreenShotRetentionDays)
    # --- Очистка SQLite-данных старше N дней (retention) ---
    'cleanup_enabled': '1',          # включить автоматическую очистку
    'cleanup_retention_days': '15',  # хранить данные не старше 15 дней
    'cleanup_interval_hours': '24',  # периодичность очистки, часов
    'cleanup_remove_empty_dirs': '1',  # удалять каталоги партий целиком
    'cleanup_vacuum': '0',           # VACUUM после удаления (только при остановленном ПО станка)
    # --- Разовая миграция PK tch2200_measurement_data (добавить serial) ---
    # Устраняет потерю второго измерения, попавшего в ту же секунду, что и
    # первое (INSERT IGNORE съедал дубликат по PK без serial). Перестройка
    # PK копирует большую таблицу MyISAM целиком — выполнять в окно без
    # читателей (веб-«Обзор»); 0 = не выполнять (новые таблицы получают
    # правильный PK сразу в DDL).
    'migrate_measurement_pk': '0',
}


def get_bool(config: Dict[str, str], key: str, default: bool = False) -> bool:
    """Читает логический параметр из конфига ('1', 'yes', 'true', 'да')."""
    raw = str(config.get(key, '')).strip().lower()
    if not raw:
        return default
    return raw in ('1', 'yes', 'true', 'да', 'on', 'вкл')


def get_int(config: Dict[str, str], key: str, default: int = 0) -> int:
    """Читает целочисленный параметр из конфига."""
    try:
        return int(str(config.get(key, '')).strip())
    except (ValueError, TypeError):
        return default


def read_or_create_settings(settings_file='settings.cfg') -> Dict[str, str]:
    """Читает/создаёт файл настроек settings.cfg."""
    config = {}
    if os.path.exists(settings_file):
        with open(settings_file, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if '=' in line and not line.startswith('#'):
                    key, value = line.split('=', 1)
                    config[key.strip()] = value.strip()

    updated = False
    for key, default_value in DEFAULT_CONFIG.items():
        if key not in config:
            config[key] = default_value
            updated = True

    if updated or not os.path.exists(settings_file):
        with open(settings_file, 'w', encoding='utf-8') as f:
            for key, value in config.items():
                f.write(f"{key}={value}\n")
        logger.info(f"Файл настроек {settings_file} обновлён/создан.")

    return config


def save_settings_file(settings_file: str = 'settings.cfg',
                       updates: Optional[Dict[str, str]] = None) -> bool:
    """Атомарно (tmp + os.replace) обновляет/добавляет ключи в settings.cfg.

    Порядок существующих строк и комментарии сохраняются; значение из
    updates перезаписывает совпадающий ключ, отсутствующий ключ
    добавляется в конец. Используется вкладкой «Настройки»
    веб-интерфейса (папки синхронизации, подключение к БД).
    """
    updates = {str(k): str(v) for k, v in (updates or {}).items()}
    lines: List[str] = []
    written = set()
    if os.path.exists(settings_file):
        with open(settings_file, 'r', encoding='utf-8') as f:
            raw_lines = f.read().splitlines()
        for line in raw_lines:
            stripped = line.strip()
            if stripped and '=' in stripped and not stripped.startswith('#'):
                key = stripped.split('=', 1)[0].strip()
                if key in updates:
                    lines.append(f"{key}={updates[key]}")
                    written.add(key)
                    continue
            if line:
                lines.append(line)
    for key, value in updates.items():
        if key not in written:
            lines.append(f"{key}={value}")
    tmp = settings_file + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + ('\n' if lines else ''))
        os.replace(tmp, settings_file)
        return True
    except OSError as e:
        logger.warning(f"Не удалось обновить файл настроек {settings_file}: {e}")
        return False


def get_program_option(mysql_conn, options_id: int, param_name: str) -> Optional[str]:
    """Значение параметра по имени из program_options_service (или None)."""
    cursor = mysql_conn.cursor()
    try:
        cursor.execute(
            "SELECT Value FROM program_options_service WHERE ID = %s AND Parametr = "
            "(SELECT ID FROM program_options_parameters WHERE Name = %s)",
            (options_id, param_name))
        row = cursor.fetchone()
        return row[0] if row else None
    except MySQLError as e:
        logger.error(f"Ошибка чтения параметра {param_name} из program_options_service: {e}")
        return None
    finally:
        cursor.close()


def save_program_option(mysql_conn, options_id: int, param_name: str, value: str) -> bool:
    """Сохраняет значение параметра в program_options_service (UPDATE/INSERT).

    Параметр ищется в справочнике program_options_parameters по имени;
    если записи для этого ID ещё нет — вставляется. Так вкладка
    «Настройки» веб-интерфейса меняет RunFileDirectory /
    OptionsFileDirectory на сервере (в БД).
    """
    cursor = mysql_conn.cursor()
    try:
        cursor.execute("SELECT ID FROM program_options_parameters WHERE Name = %s",
                       (param_name,))
        row = cursor.fetchone()
        if not row:
            logger.error(f"Параметр {param_name!r} не найден в program_options_parameters")
            return False
        param_id = row[0]
        cursor.execute(
            "SELECT Value FROM program_options_service WHERE ID = %s AND Parametr = %s",
            (options_id, param_id))
        if cursor.fetchone() is not None:
            cursor.execute(
                "UPDATE program_options_service SET Value = %s "
                "WHERE ID = %s AND Parametr = %s",
                (value, options_id, param_id))
        else:
            cursor.execute(
                "INSERT INTO program_options_service (ID, Parametr, Value) "
                "VALUES (%s, %s, %s)",
                (options_id, param_id, value))
        mysql_conn.commit()
        logger.info(f"Сохранён параметр {param_name}={value!r} в program_options_service "
                    f"(ID={options_id})")
        return True
    except MySQLError as e:
        logger.error(f"Ошибка сохранения параметра {param_name} в program_options_service: {e}")
        try:
            mysql_conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        cursor.close()


def get_local_ip() -> str:
    """Возвращает локальный IP-адрес (не 127.0.0.1)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return socket.gethostbyname(socket.gethostname())


def get_machine_type(mysql_conn, serial: str) -> Optional[int]:
    """Ищет запись в таблице machines по Serial_N, возвращает M_Type или None."""
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT M_Type FROM machines WHERE Serial_N = %s", (serial,))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


def get_program_options_type(mysql_conn, machine_type: int) -> List[Dict[str, Any]]:
    """Возвращает все записи из program_options_type для данного Type (ID)."""
    cursor = mysql_conn.cursor(dictionary=True)
    cursor.execute("SELECT ID, Parametr, Value FROM program_options_type WHERE ID = %s", (machine_type,))
    rows = cursor.fetchall()
    cursor.close()
    logger.debug(f"Для machine_type={machine_type} найдено {len(rows)} записей в program_options_type")
    return rows


def get_program_options_id(mysql_conn, serial: str, ip: str) -> Optional[int]:
    """Проверяет наличие записи в program_options_id с данным serial и ip, возвращает ID или None."""
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT ID FROM program_options_id WHERE Serial = %s AND IP = %s", (serial, ip))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


def create_program_options_id(mysql_conn, serial: str, ip: str, machine_type: int) -> int:
    """Создаёт запись в program_options_id, возвращает новый ID."""
    cursor = mysql_conn.cursor()
    cursor.execute("""
        INSERT INTO program_options_id (Type, IP, Serial, Machine_Type)
        VALUES (%s, %s, %s, %s)
    """, (machine_type, ip, serial, machine_type))
    mysql_conn.commit()
    new_id = cursor.lastrowid
    cursor.close()
    logger.info(f"Создана запись в program_options_id с ID={new_id}")
    return new_id


def ensure_program_options_registration(mysql_conn, options_id: int) -> None:
    """Проверка колонок Date_Registration и WEB записи program_options_id.

    Вызывается при проверке таблицы program_options_id (load_settings):
    * если в колонке Date_Registration даты нет (NULL или пусто) —
      вписывается текущая дата и время;
    * в колонку WEB добавляется отметка ``PythonHTTP`` (если её там ещё
      нет); существующее значение сохраняется — отметка дописывается
      через запятую.

    Проверка выполняется и для вновь созданной, и для найденной записи.
    Отсутствие колонок Date_Registration/WEB в старой базе не прерывает
    работу: пишется WARNING, синхронизация продолжается.
    """
    cursor = mysql_conn.cursor()
    try:
        cursor.execute(
            "SELECT Date_Registration, WEB FROM program_options_id WHERE ID = %s",
            (options_id,))
        row = cursor.fetchone()
        if row is None:
            logger.warning(
                f"Запись program_options_id с ID={options_id} не найдена — "
                "Date_Registration/WEB не проверялись")
            return

        date_reg, web = row[0], row[1]
        web_str = str(web).strip() if web is not None else ''
        needs_date = date_reg is None or str(date_reg).strip() == ''
        needs_web = 'pythonhttp' not in web_str.lower()
        if not needs_date and not needs_web:
            return

        if needs_date:
            now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            cursor.execute(
                "UPDATE program_options_id SET Date_Registration = %s WHERE ID = %s",
                (now_str, options_id))
            logger.info(f"Date_Registration пуста — внесена текущая дата "
                        f"{now_str} (program_options_id ID={options_id})")

        if needs_web:
            new_web = f"{web_str},PythonHTTP" if web_str else 'PythonHTTP'
            cursor.execute(
                "UPDATE program_options_id SET WEB = %s WHERE ID = %s",
                (new_web, options_id))
            if web_str:
                logger.info(f"В WEB добавлена отметка PythonHTTP: "
                            f"{new_web} (program_options_id ID={options_id})")
            else:
                logger.info(f"В WEB внесена отметка PythonHTTP "
                            f"(program_options_id ID={options_id})")

        mysql_conn.commit()
    except MySQLError as e:
        logger.warning(
            f"Не удалось проверить Date_Registration/WEB для ID={options_id}: {e} "
            "(возможно, в таблице program_options_id нет этих колонок)")
        try:
            mysql_conn.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        cursor.close()


def copy_options_to_service(mysql_conn, options_id: int, type_rows: List[Dict[str, Any]]):
    """Копирует записи из program_options_type в program_options_service для данного options_id."""
    cursor = mysql_conn.cursor()
    inserted = 0
    for row in type_rows:
        try:
            cursor.execute("""
                INSERT INTO program_options_service (ID, Parametr, Value)
                VALUES (%s, %s, %s)
            """, (options_id, row['Parametr'], row['Value']))
            inserted += 1
        except MySQLError as e:
            logger.error(f"Ошибка при вставке параметра Parametr={row['Parametr']} для ID={options_id}: {e}")
    mysql_conn.commit()
    cursor.close()
    logger.info(f"Скопировано {inserted} из {len(type_rows)} параметров в program_options_service для ID={options_id}")


def get_options_service(mysql_conn, options_id: int) -> List[Dict[str, Any]]:
    """Возвращает все записи из program_options_service для данного ID."""
    cursor = mysql_conn.cursor(dictionary=True)
    cursor.execute("SELECT Parametr, Value FROM program_options_service WHERE ID = %s", (options_id,))
    rows = cursor.fetchall()
    cursor.close()
    return rows


def get_parameter_name(mysql_conn, param_id: int) -> Optional[str]:
    """Возвращает имя параметра из program_options_parameters по ID."""
    cursor = mysql_conn.cursor()
    cursor.execute("SELECT Name FROM program_options_parameters WHERE ID = %s", (param_id,))
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row else None


def load_settings(mysql_conn, serial: str) -> Dict[str, Any]:
    logger.info(f"Серийный номер установки: {serial}")
    ip = get_local_ip()
    logger.info(f"IP адрес ПК: {ip}")

    options_id = get_program_options_id(mysql_conn, serial, ip)
    machine_type = None

    if options_id is None:
        # Нет записи в program_options_id – создаём новую
        machine_type = get_machine_type(mysql_conn, serial)
        if machine_type is None:
            raise ValueError(f"Серийный номер {serial} не найден в таблице machines")
        logger.info(f"Тип установки (M_Type): {machine_type}")

        options_id = create_program_options_id(mysql_conn, serial, ip, machine_type)

        type_rows = get_program_options_type(mysql_conn, machine_type)
        if type_rows:
            copy_options_to_service(mysql_conn, options_id, type_rows)
        else:
            logger.warning(f"Для типа {machine_type} нет записей в program_options_type")
    else:
        logger.info(f"Найдена существующая запись в program_options_id с ID={options_id}")

    # Проверка Date_Registration/WEB: если даты нет — вписываем текущую,
    # в WEB добавляем отметку PythonHTTP (и для новой, и для найденной записи)
    ensure_program_options_registration(mysql_conn, options_id)

    # Теперь всегда получаем service_rows для данного options_id
    service_rows = get_options_service(mysql_conn, options_id)
    if not service_rows:
        logger.info(f"Для options_id={options_id} нет записей в program_options_service. Копируем из шаблона.")
        # Получаем Machine_Type (из program_options_id или из machines)
        cursor = mysql_conn.cursor()
        cursor.execute("SELECT Machine_Type FROM program_options_id WHERE ID = %s", (options_id,))
        row = cursor.fetchone()
        cursor.close()
        if row and row[0] is not None:
            machine_type = row[0]
        else:
            machine_type = get_machine_type(mysql_conn, serial)
            if machine_type is None:
                raise ValueError(f"Не удалось определить тип установки для options_id={options_id}")

        logger.info(f"Тип установки: {machine_type}")
        type_rows = get_program_options_type(mysql_conn, machine_type)
        if type_rows:
            copy_options_to_service(mysql_conn, options_id, type_rows)
        else:
            logger.warning(f"Для типа {machine_type} нет записей в program_options_type")
        # После копирования снова получаем записи
        service_rows = get_options_service(mysql_conn, options_id)

    settings = {}
    table_data = []
    for row in service_rows:
        param_id = row['Parametr']
        value = row['Value']
        name = get_parameter_name(mysql_conn, param_id) or f"param_{param_id}"
        settings[name] = value
        table_data.append([name, value])

    if table_data:
        print("\n" + "="*60)
        print("ЗАГРУЖЕННЫЕ НАСТРОЙКИ")
        print(tabulate(table_data, headers=["Параметр", "Значение"], tablefmt="grid"))
        print("="*60 + "\n")
    else:
        logger.warning("Нет параметров для отображения")

    settings['_options_id'] = options_id
    settings['_serial'] = serial
    settings['_ip'] = ip
    return settings
