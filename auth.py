"""Авторизация TCH2200 по таблице пользователей MySQL (по образцу RoketBot).

Логин и пароль проверяются по таблице пользователей (по умолчанию
`пользователи`; если её нет — пробуется `users`). Роль берётся из поля
Role (id) и раскрывается через справочник users_roles_id (колонка Name).
Доступ даётся только двум ролям:

  * «Администратор»  — полный доступ (запуск синхронизации, все страницы);
  * «Оператор ПСИ»   — просмотр данных (обзор, измерения, запуски, журнал).

Пароли в таблице пользователей: сравниваются открытым текстом, а если в БД
хранится hex-хеш длиной 32/40/64 символов — по MD5/SHA-1/SHA-256. Пустой
пароль в БД не даёт войти.

Имена таблиц/ролей настраиваются в settings.cfg (auth_users_table,
auth_roles_table, auth_admin_role, auth_operator_role, auth_col_login,
auth_col_password, auth_col_role).

Сессии: случайный токен в HttpOnly-cookie `tch2200_session` + серверный
словарь с TTL (auth_session_hours, по умолчанию 12 часов). Перезапуск
приложения сбрасывает все сессии. Попытки входа ограничены: не более 8 за
минуту с одного IP (защита от перебора).

При первом старте ensure_auth_tables() создаёт справочник ролей и таблицу
пользователей, добавляет обе роли и, если пользователей нет, —
администратора admin с паролем auth_default_admin_password (сменить!).
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from typing import Optional

import mysql.connector
from mysql.connector import Error as MySQLError

import sql_logging

logger = logging.getLogger(__name__)

ROLE_ADMIN = "Администратор"
ROLE_OPERATOR = "Оператор ПСИ"

SESSION_COOKIE = "tch2200_session"
_LOGIN_MAX_PER_MINUTE = 8
_sessions: dict[str, dict] = {}
_sessions_lock = threading.Lock()
_login_attempts: dict[str, list[float]] = {}
_login_lock = threading.Lock()


class AuthUnavailable(Exception):
    """Схема авторизации в БД не готова (нет таблиц/колонок)."""


# --------------------------------------------------------------- настройки
_LOGIN_CANDIDATES = ("login", "логин", "username", "user", "name", "имя",
                     "email", "почта")
_PASSWORD_CANDIDATES = ("password", "пароль", "pass", "passwd", "pwd")
_ROLE_CANDIDATES = ("role", "роль", "role_id", "id_role", "users_roles_id")


def _cfg(config: dict, key: str, default: str) -> str:
    raw = str(config.get(key, "") or "").strip()
    return raw or default


def _sql_config(config: dict) -> dict:
    """Параметры подключения MySQL из settings.cfg (включая порт)."""
    params = {k: config[k] for k in ["host", "user", "password", "database", "charset"]
              if k in config}
    try:
        port = int(str(config.get("port", "") or "").strip() or "3306")
    except ValueError:
        port = 3306
    params["port"] = port
    return params


def _connect(config: dict):
    """Подключение MySQL с ограничением ожидания (web_db_connect_timeout, сек):
    недоступный сервер не должен «висеть» на странице входа."""
    params = _sql_config(config)
    try:
        timeout = int(str(config.get("web_db_connect_timeout", "") or "").strip() or 10)
    except ValueError:
        timeout = 10
    params["connection_timeout"] = max(1, min(3600, timeout))
    return sql_logging.wrap_connection(mysql.connector.connect(**params))


# ------------------------------------------------------------- сессии
def session_ttl_seconds(config: dict | None = None) -> int:
    hours = 12.0
    if config:
        try:
            hours = float(_cfg(config, "auth_session_hours", "12") or "12")
        except ValueError:
            hours = 12.0
    return max(1, int(hours * 3600))


def _prune_sessions() -> None:
    now = time.time()
    with _sessions_lock:
        for token, session in list(_sessions.items()):
            if session["expires"] < now:
                _sessions.pop(token, None)


def create_session(config: dict, username: str, role: str, is_admin: bool) -> str:
    _prune_sessions()
    token = secrets.token_urlsafe(32)
    with _sessions_lock:
        _sessions[token] = {
            "username": username,
            "role": role,
            "is_admin": is_admin,
            "expires": time.time() + session_ttl_seconds(config),
        }
    return token


def get_session(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    with _sessions_lock:
        session = _sessions.get(token)
        if session is None:
            return None
        if session["expires"] < time.time():
            _sessions.pop(token, None)
            return None
        return dict(session)


def drop_session(token: Optional[str]) -> None:
    if token:
        with _sessions_lock:
            _sessions.pop(token, None)


def active_sessions() -> int:
    _prune_sessions()
    with _sessions_lock:
        return len(_sessions)


# ------------------------------------------------- ограничение попыток
def login_allowed(ip: str) -> bool:
    """Не более 8 попыток входа в минуту с одного IP."""
    now = time.time()
    with _login_lock:
        recent = [t for t in _login_attempts.get(ip, []) if now - t < 60.0]
        if len(recent) >= _LOGIN_MAX_PER_MINUTE:
            _login_attempts[ip] = recent
            return False
        recent.append(now)
        _login_attempts[ip] = recent
        return True


# ------------------------------------------------- проверка пароля/ролей
def _verify_password(stored: str, given: str) -> bool:
    stored = str(stored or "")
    if not stored.strip():
        return False  # пустой пароль в БД не даёт войти
    if secrets.compare_digest(stored.encode("utf-8"), given.encode("utf-8")):
        return True
    h = stored.strip().lower()
    algo = {32: "md5", 40: "sha1", 64: "sha256"}.get(len(h))
    if algo and all(c in "0123456789abcdef" for c in h):
        digest = hashlib.new(algo, given.encode("utf-8")).hexdigest()
        return secrets.compare_digest(h, digest)
    return False


def _password_method(stored: str, given: str) -> str:
    """Как сверялся пароль — только для лога (сам пароль не печатается)."""
    stored = str(stored or "")
    if secrets.compare_digest(stored.encode("utf-8"), given.encode("utf-8")):
        return "открытый текст"
    h = stored.strip().lower()
    algo = {32: "MD5", 40: "SHA-1", 64: "SHA-256"}.get(len(h))
    if algo and all(c in "0123456789abcdef" for c in h):
        return f"хеш {algo}"
    return "неизвестный формат"


def _table_columns(conn, table: str) -> list[str]:
    """Колонки таблицы в текущей схеме (пустой список = таблицы нет)."""
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
            (table,))
        rows = cursor.fetchall()
        return [str(r[0]) for r in rows]
    finally:
        cursor.close()


def _pick_column(columns: list[str], configured: str, candidates: tuple) -> Optional[str]:
    """Колонка по имени из settings.cfg (без учёта регистра) или по синонимам."""
    if configured:
        for col in columns:
            if col.lower() == configured.strip().lower():
                return col
    lowered = {col.lower(): col for col in columns}
    for cand in candidates:
        got = lowered.get(cand.lower())
        if got:
            return got
    return None


def _resolve_role_name(conn, roles_table: str, role_id) -> Optional[str]:
    """Имя роли из справочника ролей по id (None, если справочника нет)."""
    try:
        columns = _table_columns(conn, roles_table)
        if not columns:
            return None
        id_col = _pick_column(columns, "id", ("id",))
        name_col = _pick_column(columns, "name", ("name", "название", "имя"))
        if not id_col or not name_col:
            return None
        cursor = conn.cursor()
        try:
            cursor.execute(
                f"SELECT `{name_col}` FROM `{roles_table}` WHERE `{id_col}` = %s LIMIT 1",
                (role_id,))
            row = cursor.fetchone()
        finally:
            cursor.close()
        if row and row[0] is not None:
            return str(row[0]).strip()
    except MySQLError as e:
        logger.warning("Не удалось получить имя роли (id=%s): %s", role_id, e)
    return None


def _authenticate_db(config: dict, username: str, password: str) -> dict:
    """Проверка логина/пароля по БД с пошаговым логом в консоль.

    Каждая строка показывает, на каком шаге находится проверка входа и
    сколько он занял; пароль нигде не печатается. Помогает увидеть на месте,
    почему вход не проходит (нет таблицы/колонок, пользователь не найден,
    пароль не совпал, роль не разрешена) или долго выполняется.
    """
    users_table = _cfg(config, "auth_users_table", "пользователи")
    roles_table = _cfg(config, "auth_roles_table", "users_roles_id")
    admin_role = _cfg(config, "auth_admin_role", ROLE_ADMIN)
    operator_role = _cfg(config, "auth_operator_role", ROLE_OPERATOR)
    t0 = time.perf_counter()
    conn = _connect(config)
    logger.info(f"Авторизация: подключение к MySQL {config.get('host')}/"
                f"{config.get('database')} — готово за "
                f"{(time.perf_counter() - t0) * 1000:.0f} мс")
    deny = {"ok": False, "mode": "db"}
    try:
        columns = _table_columns(conn, users_table)
        if not columns and users_table.lower() != "users":
            logger.info(f"Авторизация: таблица '{users_table}' не найдена — "
                        "пробую таблицу 'users'")
            users_table = "users"
            columns = _table_columns(conn, users_table)
        if not columns:
            raise AuthUnavailable(
                f"Таблица пользователей {users_table!r} не найдена в БД")
        login_col = _pick_column(columns, _cfg(config, "auth_col_login", ""), _LOGIN_CANDIDATES)
        password_col = _pick_column(columns, _cfg(config, "auth_col_password", ""), _PASSWORD_CANDIDATES)
        role_col = _pick_column(columns, _cfg(config, "auth_col_role", "Role"), _ROLE_CANDIDATES)
        if not login_col or not password_col:
            raise AuthUnavailable(
                f"В таблице {users_table!r} не найдены колонки логина/пароля")
        logger.info(f"Авторизация: таблица '{users_table}', колонки: "
                    f"логин='{login_col}', пароль='{password_col}', "
                    f"роль='{role_col or '—'}'")
        cursor = conn.cursor()
        try:
            t_q = time.perf_counter()
            cursor.execute(
                f"SELECT * FROM `{users_table}` WHERE `{login_col}` = %s LIMIT 1",
                (username,))
            row = cursor.fetchone()
            logger.info(f"Авторизация: поиск пользователя '{username}' в "
                        f"'{users_table}' — {'найден' if row else 'НЕ найден'} "
                        f"за {(time.perf_counter() - t_q) * 1000:.0f} мс")
            if row is None:
                return {**deny, "error": "Неверный логин или пароль"}
            names = [c[0] for c in cursor.description]
            record = dict(zip(names, row))
        finally:
            cursor.close()
        ok = _verify_password(str(record.get(password_col) or ""), password)
        if not ok:
            stored = str(record.get(password_col) or "")
            logger.info(f"Авторизация: пароль для '{username}' НЕ совпал "
                        f"(в БД {'пустой пароль' if not stored.strip() else _password_method(stored, password)}) — отказ")
            return {**deny, "error": "Неверный логин или пароль"}
        logger.info(f"Авторизация: пароль для '{username}' совпал "
                    f"({_password_method(str(record.get(password_col) or ''), password)})")
        role_id = record.get(role_col) if role_col else None
        if role_id in (None, ""):
            logger.info(f"Авторизация: у пользователя '{username}' не указана роль — отказ")
            return {**deny,
                    "error": f"У пользователя не указана роль (нужна «{admin_role}» "
                             f"или «{operator_role}»)"}
        t_r = time.perf_counter()
        role_name = _resolve_role_name(conn, roles_table, role_id) or str(role_id)
        logger.info(f"Авторизация: роль id={role_id} → '{role_name}' за "
                    f"{(time.perf_counter() - t_r) * 1000:.0f} мс")
        if role_name.lower() == admin_role.strip().lower():
            logger.info(f"Авторизация: вход разрешён для '{username}' "
                        f"(роль «{role_name}», полный доступ) — итог за "
                        f"{(time.perf_counter() - t0) * 1000:.0f} мс")
            return {"ok": True, "mode": "db", "username": username,
                    "role": role_name, "is_admin": True}
        if role_name.lower() == operator_role.strip().lower():
            logger.info(f"Авторизация: вход разрешён для '{username}' "
                        f"(роль «{role_name}», только просмотр) — итог за "
                        f"{(time.perf_counter() - t0) * 1000:.0f} мс")
            return {"ok": True, "mode": "db", "username": username,
                    "role": role_name, "is_admin": False}
        logger.info(f"Авторизация: вход отклонён для '{username}' — роль "
                    f"«{role_name}» не в списке разрешённых")
        return {**deny,
                "error": f"Роль «{role_name}» не разрешена: доступны только "
                         f"«{admin_role}» и «{operator_role}»"}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def authenticate(config: dict, username: str, password: str) -> dict:
    """Проверить учётные данные по таблице пользователей MySQL.

    Возвращает {'ok': True, 'username', 'role', 'is_admin'} или
    {'ok': False, 'error': ...}. Пароль никуда не пишется.
    """
    username = (username or "").strip()[:128]
    password = password or ""
    if not username or not password:
        return {"ok": False, "error": "Укажите логин и пароль"}
    try:
        return _authenticate_db(config, username, password)
    except AuthUnavailable as e:
        logger.error("Авторизация через БД недоступна: %s", e)
        return {"ok": False, "error": str(e)}
    except MySQLError as e:
        logger.error("Ошибка БД при авторизации: %s", e)
        return {"ok": False, "error": f"Ошибка подключения к базе данных: {e}"}


# --------------------------------------------- создание таблиц/ролей
def ensure_auth_tables(config: dict) -> dict:
    """Создаёт справочник ролей и таблицу пользователей (если их нет).

    Добавляет роли «Администратор» и «Оператор ПСИ»; если таблица
    пользователей пуста — создаёт admin с паролем из settings.cfg
    (auth_default_admin_password, по умолчанию 'admin' — сменить!).
    Возвращает отчёт для лога.
    """
    users_table = _cfg(config, "auth_users_table", "пользователи")
    roles_table = _cfg(config, "auth_roles_table", "users_roles_id")
    admin_role = _cfg(config, "auth_admin_role", ROLE_ADMIN)
    operator_role = _cfg(config, "auth_operator_role", ROLE_OPERATOR)
    default_password = _cfg(config, "auth_default_admin_password", "admin")
    report = {"roles_created": [], "admin_created": False, "table_created": []}
    conn = _connect(config)
    cursor = conn.cursor()
    try:
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS `{roles_table}` (
                ID INT AUTO_INCREMENT PRIMARY KEY,
                Name VARCHAR(100) NOT NULL,
                UNIQUE KEY unique_role_name (Name)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS `{users_table}` (
                ID INT AUTO_INCREMENT PRIMARY KEY,
                Login VARCHAR(100) NOT NULL,
                Password VARCHAR(128) DEFAULT '',
                Role INT DEFAULT NULL,
                FullName VARCHAR(255) DEFAULT '',
                UNIQUE KEY unique_login (Login)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_general_ci
        """)
        # роли
        for role_name in (admin_role, operator_role):
            cursor.execute(f"SELECT ID FROM `{roles_table}` WHERE Name = %s", (role_name,))
            if cursor.fetchone() is None:
                cursor.execute(f"INSERT INTO `{roles_table}` (Name) VALUES (%s)", (role_name,))
                report["roles_created"].append(role_name)
        # пользователь admin при пустой таблице
        cursor.execute(f"SELECT COUNT(*) FROM `{users_table}`")
        if (cursor.fetchone() or [0])[0] == 0:
            cursor.execute(f"SELECT ID FROM `{roles_table}` WHERE Name = %s", (admin_role,))
            row = cursor.fetchone()
            admin_role_id = row[0] if row else None
            cursor.execute(
                f"INSERT INTO `{users_table}` (Login, Password, Role, FullName) "
                f"VALUES (%s, %s, %s, %s)",
                ("admin", default_password, admin_role_id, "Администратор"))
            report["admin_created"] = True
        conn.commit()
    finally:
        cursor.close()
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    if report["roles_created"]:
        logger.info(f"Созданы роли: {', '.join(report['roles_created'])}")
    if report["admin_created"]:
        logger.warning("Создан пользователь по умолчанию: admin. "
                       "СМЕНИТЕ ПАРОЛЬ после первого входа!")
    return report
