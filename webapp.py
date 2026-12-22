"""Веб-интерфейс TCH2200 на FastAPI.

Возможности:
* вход по таблице пользователей MySQL с ролями «Администратор» и
  «Оператор ПСИ» (по образцу RoketBot, модуль auth.py);
* страницы: Обзор (состояние синхронизации, статистика), Измерения
  (фильтры + экспорт CSV), Запуски (ItemRun), Журнал (sync_log);
* роли: Администратор — полный доступ и кнопка «Синхронизировать сейчас»,
  Оператор ПСИ — просмотр;
* работа в общей сети: сервер слушает web_host (по умолчанию 0.0.0.0),
  в консоль выводятся адреса LAN;
* фоновая синхронизация измерений в том же процессе (sync_service.py) —
  можно запустить веб-интерфейс как единственную службу станции:
      python webapp.py
  Консольный режим python To_msql.py остаётся как раньше.

Запуск:  pip install -r requirements.txt && python webapp.py
"""
from __future__ import annotations

import csv
import datetime
import io
import logging
import os
import time
from contextlib import contextmanager
from urllib.parse import quote

import mysql.connector
from mysql.connector import Error as MySQLError
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import auth
from config_loader import (get_bool, get_int, get_local_ip, read_or_create_settings,
                           get_program_option, get_program_options_id,
                           save_program_option, save_settings_file)
from mail_logger import MailLoggingHandler, get_mail_logger, init_mail_logger
import sql_logging
from sync_config import create_config_tables
from sync_service import SyncWorker, build_worker
from screen_sync import ScreenShotWorker
from To_msql import create_mysql_tables_if_not_exist

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

APP_CONFIG: dict = {}
_worker: SyncWorker | None = None
_screen_worker: ScreenShotWorker | None = None
# файл настроек (используется вкладкой «Настройки» для записи;
# задаётся в main() значением --settings)
_settings_file: str = "settings.cfg"

# ------------------------------------------------------------- страница «Файлы»
#: Каталоги скачивания/загрузки страницы «Файлы» (SetupFileDirectory)
FILES_DIR_KEY = "SetupFileDirectory"
FILES_DIR_TITLE = "Файлы настройки/профили"
#: Белый список расширений (по образцу WebFileTransfer JavaSync_New +
#: конфигурационные базы .db станции ТЧХ2200 и файлы .occ/.acc)
FILES_ALLOWED_EXT = {
    "qcc", "mct", "mdl", "rpt", "set", "stp", "st8", "prn",
    "mdb", "dat", "csv", "txt", "log",
    "tpr", "xml", "json", "ini", "cfg", "db",
    "zip", "rar", "7z",
    "xls", "xlsx",
    "png", "jpg", "jpeg", "bmp",
    "occ", "acc",
}
FILES_PAGE_SIZE = 50
FILES_MAX_UPLOAD_MB = 50

# Колонки таблиц измерений/запусков в веб-интерфейсе
MEAS_COLUMNS = [
    ("serial", "Серийный"), ("msk_name", "МСК"), ("batch_id", "Партия"),
    ("RunId", "Запуск"), ("TimeStamp", "Время"), ("Temperature", "Темп."),
    ("Status", "Статус"), ("FR", "FR"), ("FR_STATUS", "FR ст."),
    ("FL", "FL"), ("FL_STATUS", "FL ст."), ("RR", "RR"), ("RL", "RL"),
    ("Q", "Q"), ("L", "L"), ("C0", "C0"), ("PWR", "PWR"), ("Mode", "Режим"),
]
RUN_COLUMNS = [
    ("msk_name", "МСК"), ("batch_id", "Партия"), ("RunId", "Запуск"),
    ("StartDate", "Начало"), ("StopDate", "Конец"), ("Duration", "Длит., с"),
    ("State", "Состояние"), ("Tolerance", "Допуск"), ("Power", "Power"),
    ("Resistance", "R"), ("Mode", "Режим"),
]

PUBLIC_PATHS = ("/login", "/static", "/api/health")


def _setting_int(cfg: dict, key: str, default: int) -> int:
    """Целочисленная настройка из settings.cfg с ограничением 1..3600 с."""
    try:
        value = int(str(cfg.get(key, "") or "").strip() or default)
    except ValueError:
        value = default
    return max(1, min(3600, value))


@contextmanager
def db_conn(statement_timeout: int | None = None):
    """Отдельное подключение MySQL на запрос (настройки из settings.cfg).

    Ограничения (web_db_connect_timeout / web_lock_wait_timeout, сек) не дают
    странице «висеть вечно», если MySQL недоступен или таблица заблокирована
    долгой вставкой/ALTER: запрос завершится ошибкой с понятным сообщением
    («Ошибка БД…»), а не бесконечной загрузкой в браузере. Таблицы данных
    MyISAM блокируются записью целиком, поэтому lock_wait_timeout на них не
    действует; дополнительно задаётся серверный лимит времени выполнения
    SELECT (MariaDB max_statement_time / MySQL max_execution_time) — он
    прерывает и «очередь за импортом».

    statement_timeout задаёт лимит длительности SELECT этого соединения
    в секундах (по умолчанию web_lock_wait_timeout, 10); используется
    для /api/stats, где COUNT(*) большой таблицы выполняется ~14 с.
    """
    cfg = APP_CONFIG
    conn = sql_logging.wrap_connection(
        mysql.connector.connect(
            host=cfg.get("host"), user=cfg.get("user"), password=cfg.get("password"),
            database=cfg.get("database"), charset=cfg.get("charset", "cp1251"),
            port=get_int(cfg, "port", 3306) or 3306,
            connection_timeout=_setting_int(cfg, "web_db_connect_timeout", 10)))
    try:
        if statement_timeout is not None:
            lock_wait = max(1, int(statement_timeout))
        else:
            lock_wait = _setting_int(cfg, "web_lock_wait_timeout", 10)
        cur = conn.cursor()
        try:
            cur.execute(f"SET SESSION lock_wait_timeout = {lock_wait}")
        except MySQLError:
            pass  # переменная не поддерживается сервером — работает без неё
        # серверный лимит длительности SELECT (сек в MariaDB, мс в MySQL)
        for sql in (f"SET SESSION max_statement_time = {lock_wait}",
                    f"SET SESSION max_execution_time = {lock_wait * 1000}"):
            try:
                cur.execute(sql)
            except MySQLError:
                pass  # переменная не поддерживается сервером — работает без неё
        cur.close()
        yield conn
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _rows(cursor) -> list[dict]:
    columns = [c[0] for c in cursor.description or []]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def query(sql: str, params: tuple = (), conn=None) -> list[dict]:
    """SELECT с автосозданием соединения; возвращает список словарей."""
    if conn is not None:
        cur = conn.cursor()
        cur.execute(sql, params)
        result = _rows(cur)
        cur.close()
        return result
    with db_conn() as conn:
        return query(sql, params, conn=conn)


# --------------------------------------------------------------------- app
def create_app(config: dict) -> FastAPI:
    global APP_CONFIG
    APP_CONFIG = config
    app = FastAPI(title="TCH2200", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        public = any(path == p or path.startswith(p + "/") for p in PUBLIC_PATHS)
        if not public:
            session = auth.get_session(request.cookies.get(auth.SESSION_COOKIE))
            request.state.session = session
            if session is None:
                if path.startswith("/api/"):
                    return JSONResponse({"error": "Не авторизован"}, status_code=401)
                return RedirectResponse(f"/login?next={path}", status_code=302)
        return await call_next(request)

    @app.middleware("http")
    async def access_log_middleware(request: Request, call_next):
        """Подробный лог HTTP-запросов в консоль.

        Для страниц (не /static, не /api) печатается строка начала запроса —
        «зависший» запрос виден в консоли как начало без завершения; строка
        завершения показывает статус, пользователя и длительность. Опрос
        /api/status и статика логируются, только если обрабатывались дольше
        1 с (иначе каждые 10 с засоряли бы консоль).
        """
        started = time.perf_counter()
        method, path = request.method, request.url.path
        client_ip = request.client.host if request.client else "unknown"
        is_page = not (path.startswith("/static/") or path.startswith("/api/"))
        if is_page:
            logger.info(f"HTTP: {method} {path} — начало запроса (IP {client_ip})")
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(f"HTTP: {method} {path} — исключение через "
                             f"{(time.perf_counter() - started) * 1000:.0f} мс")
            raise
        elapsed_ms = (time.perf_counter() - started) * 1000
        session = getattr(request.state, "session", None) or {}
        who = session.get("username") or "не авторизован"
        if is_page:
            logger.info(f"HTTP: {method} {path} → {response.status_code} "
                        f"за {elapsed_ms:.0f} мс ({who})")
        elif elapsed_ms > 1000:
            logger.warning(f"HTTP: {method} {path} → {response.status_code} "
                           f"за {elapsed_ms:.0f} мс ({who}) — подозрительно долго")
        return response

    def base_ctx(request: Request, **extra) -> dict:
        session = getattr(request.state, "session", None) or {}
        ctx = {
            "request": request,
            "username": session.get("username"),
            "role": session.get("role"),
            "is_admin": bool(session.get("is_admin")),
            "page": "",
            "error": None,
        }
        ctx.update(extra)
        return ctx

    def require_admin(request: Request) -> dict:
        session = getattr(request.state, "session", None)
        if not session or not session.get("is_admin"):
            raise HTTPException(status_code=403, detail="Доступно только Администратору")
        return session

    # ------------------------------------------------------------- вход/выход
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str = "/", error: str | None = None):
        if auth.get_session(request.cookies.get(auth.SESSION_COOKIE)):
            return RedirectResponse("/", status_code=302)
        return TEMPLATES.TemplateResponse(request, "login.html",
                                          {"request": request, "next": next,
                                           "error": error})

    @app.post("/login")
    def login(request: Request, username: str = Form(default=""),
              password: str = Form(default=""), next: str = Form(default="/")):
        ip = request.client.host if request.client else "unknown"
        t0 = time.perf_counter()
        logger.info(f"Вход: попытка входа, пользователь='{username[:64]}', IP={ip}")
        if not auth.login_allowed(ip):
            logger.warning(f"Вход: отклонён — превышен лимит попыток с IP {ip} "
                           "(не более 8 за минуту)")
            return RedirectResponse("/login?error=Слишком+много+попыток+входа+—+подождите+минуту",
                                    status_code=302)
        # auth.authenticate печатает в консоль пошаговый лог проверки
        # (подключение, таблица, поиск пользователя, пароль, роль)
        result = auth.authenticate(APP_CONFIG, username, password)
        mail = get_mail_logger()
        if not result.get("ok"):
            logger.warning(f"Вход: ОТКАЗ, пользователь='{username[:64]}' (IP {ip}): "
                           f"{result.get('error')} "
                           f"[{(time.perf_counter() - t0) * 1000:.0f} мс]")
            if mail is not None:
                mail.warning("Неудачная попытка входа",
                             f"IP: {ip}\nЛогин: {username[:64]}\nПричина: {result.get('error')}")
            from urllib.parse import quote
            return RedirectResponse(f"/login?error={quote(result.get('error', 'Ошибка входа'))}",
                                    status_code=302)
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        token = auth.create_session(APP_CONFIG, result["username"],
                                    result["role"], result["is_admin"])
        ttl_hours = auth.session_ttl_seconds(APP_CONFIG) / 3600
        logger.info(f"Вход: OK пользователь='{result['username']}' "
                    f"(роль: {result['role']}, админ: {'да' if result['is_admin'] else 'нет'}, "
                    f"IP: {ip}) — сессия {token[:8]}… (TTL {ttl_hours:.0f} ч), "
                    f"redirect → {safe_next} "
                    f"[всего {(time.perf_counter() - t0) * 1000:.0f} мс]")
        if mail is not None:
            mail.info("Вход в веб-интерфейс",
                      f"Пользователь: {result['username']}\nРоль: {result['role']}\nIP: {ip}")
        response = RedirectResponse(safe_next, status_code=302)
        response.set_cookie(auth.SESSION_COOKIE, token,
                            max_age=auth.session_ttl_seconds(APP_CONFIG),
                            httponly=True, samesite="lax", path="/")
        return response

    @app.get("/logout")
    async def logout(request: Request):
        auth.drop_session(request.cookies.get(auth.SESSION_COOKIE))
        response = RedirectResponse("/login", status_code=302)
        response.delete_cookie(auth.SESSION_COOKIE, path="/")
        return response

    @app.get("/api/health")
    async def health():
        return {"ok": True, "service": "TCH2200 web"}

    # ---------------------------------------------------------------- обзор
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        # Синхронный роут (не async): FastAPI выполняет его в пуле потоков,
        # поэтому долгий/заблокированный запрос MySQL не останавливает
        # обработку остальных страниц (раньше «вис» весь event loop).
        ctx = base_ctx(request, page="dashboard")
        worker = get_worker()
        mail = get_mail_logger()
        t0 = time.perf_counter()
        try:
            # Счётчики таблиц вынесены в /api/stats: страница рендерится
            # сразу после входа, значения подгружаются асинхронно, до
            # получения показываются «…» (SELECT COUNT(*) FROM
            # tch2200_measurement_data на большой таблице выполняется ~14 с
            # и раньше блокировал всю страницу).
            with db_conn() as conn:
                t_lists = time.perf_counter()
                ctx["recent_msk"] = query(
                    "SELECT ID, MSK_NAME, Create_Date, Count, SPC_NAME, REF_F, POWER "
                    "FROM tch2200_msk_id ORDER BY ID DESC LIMIT 12", conn=conn)
                cur = conn.cursor()
                cur.execute("SELECT ID, Type, Program_ID, Message, Date, IP "
                            "FROM sync_log ORDER BY ID DESC LIMIT 12")
                ctx["recent_log"] = _rows(cur)
                cur.close()
                logger.info(f"Обзор: последние МСК/события за "
                            f"{(time.perf_counter() - t_lists) * 1000:.0f} мс")
            ctx["db_ok"] = True
        except MySQLError as e:
            ctx["db_ok"] = False
            ctx["error"] = f"Нет соединения с MySQL: {e}"
            logger.warning(f"Обзор: ошибка БД за "
                           f"{(time.perf_counter() - t0) * 1000:.0f} мс: {e}")
        ctx["worker"] = worker.status() if worker else {"alive": False}
        screen = get_screen_worker()
        ctx["screen"] = screen.status() if screen else None
        ctx["mail"] = mail.stats() if mail else {"enabled": False}
        logger.info(f"Обзор: страница готова за {(time.perf_counter() - t0) * 1000:.0f} мс "
                    f"(db_ok={ctx['db_ok']}, пользователь={ctx['username'] or '?'})")
        return TEMPLATES.TemplateResponse(request, "dashboard.html", ctx)

    @app.get("/api/status")
    async def api_status():
        worker = get_worker()
        screen = get_screen_worker()
        mail = get_mail_logger()
        return {"worker": worker.status() if worker else {"alive": False},
                "screen": (screen.status() if screen else {"alive": False}),
                "mail": mail.stats() if mail else {"enabled": False},
                "sessions": auth.active_sessions()}

    @app.get("/api/stats")
    def api_stats():
        """Счётчики таблиц для «Обзора» (загружаются после входа, асинхронно).

        Вынесено из роута «/»: SELECT COUNT(*) FROM tch2200_measurement_data
        на большой таблице выполняется ~14 с и раньше останавливал отрисовку
        страницы после входа. Страница сразу показывает «…», значения
        появляются после ответа этого эндпоинта. Роут синхронный (пул
        потоков FastAPI — долгий COUNT не мешает другим страницам); лимит
        длительности сессии — web_stats_timeout (по умолчанию 30 с).
        """
        t0 = time.perf_counter()
        timeout = _setting_int(APP_CONFIG, "web_stats_timeout", 30)
        try:
            with db_conn(statement_timeout=timeout) as conn:
                counts = {}
                for key, table in (("msk", "tch2200_msk_id"),
                                   ("measurements", "tch2200_measurement_data"),
                                   ("runs", "tch2200_item_run")):
                    cur = conn.cursor()
                    cur.execute(f"SELECT COUNT(*) FROM {table}")
                    counts[key] = (cur.fetchone() or [0])[0]
                    cur.close()
            elapsed = int((time.perf_counter() - t0) * 1000)
            logger.info(f"Обзор: счётчики за {elapsed} мс "
                        f"(МСК {counts['msk']}, измерений {counts['measurements']}, "
                        f"запусков {counts['runs']}, таймаут {timeout} с)")
            return {"ok": True, "timeout_sec": timeout, "elapsed_ms": elapsed, **counts}
        except MySQLError as e:
            elapsed = int((time.perf_counter() - t0) * 1000)
            logger.warning(f"Обзор: счётчики — ошибка БД за {elapsed} мс "
                           f"(таймаут {timeout} с): {e}")
            return JSONResponse({"ok": False, "error": str(e), "elapsed_ms": elapsed},
                                status_code=503)

    @app.get("/msk/{msk_id}", response_class=HTMLResponse)
    def msk_detail(request: Request, msk_id: int):
        ctx = base_ctx(request, page="dashboard")
        try:
            rows = query("SELECT * FROM tch2200_msk_id WHERE ID = %s", (msk_id,))
            if not rows:
                raise HTTPException(status_code=404, detail="МСК не найден")
            ctx["msk"] = rows[0]
            with db_conn() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT r.RunId, r.StartDate, r.StopDate, r.Duration, r.State, "
                    "r.Tolerance, r.Power, r.Mode, "
                    "(SELECT COUNT(*) FROM tch2200_measurement_data m "
                    " WHERE m.msk_name = r.msk_name AND m.batch_id = r.batch_id "
                    "   AND m.RunId = r.RunId) AS measurements "
                    "FROM tch2200_item_run r "
                    "WHERE r.msk_name = %s AND r.batch_id = %s "
                    "ORDER BY r.RunId",
                    (rows[0]["MSK_NAME"], rows[0]["Batch_ID"]))
                ctx["runs"] = _rows(cur)
                cur.close()
        except HTTPException:
            raise
        except MySQLError as e:
            ctx["error"] = f"Ошибка БД: {e}"
            ctx["msk"] = None
            ctx["runs"] = []
        return TEMPLATES.TemplateResponse(request, "msk_detail.html", ctx)

    # ------------------------------------------------------------- измерения
    def measurement_filters(msk: str | None, batch: int | None, run: int | None,
                            date_from: str | None, date_to: str | None):
        where = ["1=1"]
        params: list = []
        if msk:
            where.append("msk_name = %s")
            params.append(msk)
        if batch is not None:
            where.append("batch_id = %s")
            params.append(batch)
        if run is not None:
            where.append("RunId = %s")
            params.append(run)
        if date_from:
            where.append("TimeStamp >= %s")
            params.append(date_from)
        if date_to:
            where.append("TimeStamp <= %s")
            params.append(date_to + " 23:59:59" if len(date_to) == 10 else date_to)
        return " AND ".join(where), tuple(params)

    @app.get("/measurements", response_class=HTMLResponse)
    def measurements(request: Request,
                           msk: str = "", batch: int | None = None,
                           run: int | None = None, date_from: str = "",
                           date_to: str = "", page: int = 1, per_page: int = 50):
        ctx = base_ctx(request, page="measurements")
        page = max(1, page)
        per_page = min(max(10, per_page), 200)
        where, params = measurement_filters(msk or None, batch, run, date_from or None, date_to or None)
        try:
            with db_conn() as conn:
                cur = conn.cursor()
                cur.execute(f"SELECT COUNT(*) FROM tch2200_measurement_data WHERE {where}", params)
                total = (cur.fetchone() or [0])[0]
                cur.close()
                cur = conn.cursor()
                cur.execute(
                    f"SELECT * FROM tch2200_measurement_data WHERE {where} "
                    f"ORDER BY msk_name, batch_id, RunId, TimeStamp DESC "
                    f"LIMIT %s OFFSET %s",
                    params + (per_page, (page - 1) * per_page))
                ctx["rows"] = _rows(cur)
                cur.close()
                cur = conn.cursor()
                cur.execute("SELECT DISTINCT msk_name FROM tch2200_msk_id ORDER BY msk_name")
                ctx["msk_names"] = [r["msk_name"] for r in _rows(cur)]
                cur.close()
            ctx["db_ok"] = True
        except MySQLError as e:
            ctx["db_ok"] = False
            ctx["error"] = f"Ошибка БД: {e}"
            ctx["rows"] = []
            ctx["msk_names"] = []
            total = 0
        ctx.update({"columns": MEAS_COLUMNS, "total": total, "page": page,
                    "per_page": per_page, "pages": max(1, (total + per_page - 1) // per_page),
                    "f_msk": msk, "f_batch": batch, "f_run": run,
                    "f_date_from": date_from, "f_date_to": date_to})
        return TEMPLATES.TemplateResponse(request, "measurements.html", ctx)

    @app.get("/measurements/export.csv")
    def measurements_export(msk: str = "", batch: int | None = None,
                                  run: int | None = None, date_from: str = "",
                                  date_to: str = ""):
        where, params = measurement_filters(msk or None, batch, run,
                                            date_from or None, date_to or None)
        try:
            rows = query(
                f"SELECT * FROM tch2200_measurement_data WHERE {where} "
                f"ORDER BY msk_name, batch_id, RunId, TimeStamp LIMIT 200000", params)
        except MySQLError as e:
            return PlainTextResponse(f"Ошибка БД: {e}", status_code=503)
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        header_ru = {"serial": "Серийный", "msk_name": "МСК", "batch_id": "Партия",
                     "RunId": "Запуск", "TimeStamp": "Время", "Temperature": "Темп.",
                     "TemperatureSetPoint": "Уст. темп.", "Status": "Статус",
                     "FR": "FR", "FR_STATUS": "FR ст.", "FL": "FL", "FL_STATUS": "FL ст.",
                     "RR": "RR", "RR_STATUS": "RR ст.", "RL": "RL", "RL_STATUS": "RL ст.",
                     "Q": "Q", "L": "L", "C0": "C0", "C1": "C1", "PWR": "PWR",
                     "Mode": "Режим", "PL": "PL", "Tolerance": "Допуск",
                     "FRFIT": "FRFIT", "FLFIT": "FLFIT", "C0C1": "C0C1",
                     "Position": "Позиция", "ThermalProfileName": "Профиль"}
        keys = list(rows[0].keys()) if rows else [c[0] for c in MEAS_COLUMNS]
        writer.writerow([header_ru.get(k, k) for k in keys])
        for r in rows:
            writer.writerow([r.get(k) for k in keys])
        out = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
        return StreamingResponse(out, media_type="text/csv",
                                 headers={"Content-Disposition":
                                          "attachment; filename=tch2200_measurements.csv"})

    # ---------------------------------------------------------------- запуски
    @app.get("/runs", response_class=HTMLResponse)
    def runs(request: Request, msk: str = "", batch: int | None = None,
                   run: int | None = None, page: int = 1, per_page: int = 50):
        ctx = base_ctx(request, page="runs")
        page = max(1, page)
        per_page = min(max(10, per_page), 200)
        where = ["1=1"]
        params: list = []
        if msk:
            where.append("msk_name = %s")
            params.append(msk)
        if batch is not None:
            where.append("batch_id = %s")
            params.append(batch)
        if run is not None:
            where.append("RunId = %s")
            params.append(run)
        where_sql = " AND ".join(where)
        try:
            with db_conn() as conn:
                cur = conn.cursor()
                cur.execute(f"SELECT COUNT(*) FROM tch2200_item_run WHERE {where_sql}", tuple(params))
                total = (cur.fetchone() or [0])[0]
                cur.close()
                cur = conn.cursor()
                cur.execute(
                    f"SELECT * FROM tch2200_item_run WHERE {where_sql} "
                    f"ORDER BY msk_name, batch_id, RunId DESC LIMIT %s OFFSET %s",
                    tuple(params) + (per_page, (page - 1) * per_page))
                ctx["rows"] = _rows(cur)
                cur.close()
                cur = conn.cursor()
                cur.execute("SELECT DISTINCT msk_name FROM tch2200_msk_id ORDER BY msk_name")
                ctx["msk_names"] = [r["msk_name"] for r in _rows(cur)]
                cur.close()
            ctx["db_ok"] = True
        except MySQLError as e:
            ctx["db_ok"] = False
            ctx["error"] = f"Ошибка БД: {e}"
            ctx["rows"] = []
            ctx["msk_names"] = []
            total = 0
        ctx.update({"columns": RUN_COLUMNS, "total": total, "page": page,
                    "per_page": per_page, "pages": max(1, (total + per_page - 1) // per_page),
                    "f_msk": msk, "f_batch": batch, "f_run": run})
        return TEMPLATES.TemplateResponse(request, "runs.html", ctx)

    # ---------------------------------------------------------------- журнал
    @app.get("/log", response_class=HTMLResponse)
    def sync_log_page(request: Request, page: int = 1):
        ctx = base_ctx(request, page="log")
        page = max(1, page)
        per_page = 100
        try:
            with db_conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM sync_log")
                total = (cur.fetchone() or [0])[0]
                cur.close()
                cur = conn.cursor()
                cur.execute("SELECT ID, Type, Program_ID, Message, Date, IP "
                            "FROM sync_log ORDER BY ID DESC LIMIT %s OFFSET %s",
                            (per_page, (page - 1) * per_page))
                ctx["rows"] = _rows(cur)
                cur.close()
            ctx["db_ok"] = True
        except MySQLError as e:
            ctx["db_ok"] = False
            ctx["error"] = f"Ошибка БД: {e}"
            ctx["rows"] = []
            total = 0
        ctx.update({"total": total, "page": page, "per_page": per_page,
                    "pages": max(1, (total + per_page - 1) // per_page)})
        return TEMPLATES.TemplateResponse(request, "log.html", ctx)

    # -------------------------------------------------- управление (админ)
    @app.post("/sync/now")
    async def sync_now(request: Request):
        require_admin(request)
        worker = get_worker()
        if worker is None or not worker.trigger_now():
            raise HTTPException(status_code=409,
                                detail="Фоновая синхронизация не запущена "
                                       "(запустите webapp.py без --no-sync)")
        logger.info("Запуск синхронизации вручную из веб-интерфейса")
        return RedirectResponse("/", status_code=302)

    @app.post("/cleanup/now")
    async def cleanup_now(request: Request):
        """Ручная очистка SQLite-данных старше cleanup_retention_days (админ)."""
        require_admin(request)
        worker = get_worker()
        if worker is None or not worker.trigger_cleanup():
            raise HTTPException(status_code=409,
                                detail="Фоновая синхронизация не запущена — "
                                       "очистка выполняется её воркером "
                                       "(или используйте tools/cleanup_now.py)")
        logger.info("Запуск очистки SQLite вручную из веб-интерфейса")
        return RedirectResponse("/", status_code=302)

    # ------------------------------------------------------------- настройки
    def _current_options_id(worker: SyncWorker | None, conn) -> int | None:
        """ID записи program_options_id для этого ПК (из воркера или из БД)."""
        if worker is not None and worker.settings:
            oid = worker.settings.get("_options_id")
            if oid is not None:
                return oid
        serial = str(APP_CONFIG.get("serial", "") or "")
        try:
            return get_program_options_id(conn, serial, get_local_ip())
        except MySQLError:
            return None

    def _folder_settings_ctx(worker: SyncWorker | None) -> dict:
        """Текущие значения папок синхронизации (воркер + локальное зеркало)."""
        run_local = str(APP_CONFIG.get("run_file_directory", "") or "")
        opt_local = str(APP_CONFIG.get("options_file_directory", "") or "")
        if worker is not None and worker.settings:
            run_dir = str(worker.settings.get("RunFileDirectory", "") or "") or run_local
            opt_dir = str(worker.settings.get("OptionsFileDirectory", "") or "") or opt_local
        else:
            run_dir, opt_dir = run_local, opt_local
        return {"run_dir": run_dir, "options_dir": opt_dir,
                "run_dir_local": run_local, "options_dir_local": opt_local}

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, saved: str = "", error: str = ""):
        """Вкладка «Настройки»: папки синхронизации и подключение к БД.

        Доступна только Администратору (не-администратор редиректится на
        «Обзор»). Значения папок показываются из трёх источников: БД
        (program_options_service), локальное зеркало (settings.cfg) и
        применяемое сейчас (настройки воркера).
        """
        session = getattr(request.state, "session", None) or {}
        if not session.get("is_admin"):
            return RedirectResponse("/", status_code=302)
        worker = get_worker()
        ctx = base_ctx(request, page="settings")
        ctx.update(_folder_settings_ctx(worker))
        ctx["saved"] = saved
        if error:
            ctx["error"] = error
        try:
            with db_conn() as conn:
                options_id = _current_options_id(worker, conn)
                ctx["db_run_dir"] = (get_program_option(conn, options_id, "RunFileDirectory")
                                     if options_id is not None else None)
                ctx["db_options_dir"] = (get_program_option(conn, options_id, "OptionsFileDirectory")
                                         if options_id is not None else None)
            ctx["db_ok"] = True
        except MySQLError as e:
            ctx["db_ok"] = False
            ctx["db_run_dir"] = ctx["db_options_dir"] = None
            if not error:
                ctx["error"] = f"БД недоступна: {e}"
        # поля подключения к БД (локальный settings.cfg)
        ctx["db_host"] = str(APP_CONFIG.get("host", "") or "")
        ctx["db_port"] = get_int(APP_CONFIG, "port", 3306) or 3306
        ctx["db_user"] = str(APP_CONFIG.get("user", "") or "")
        ctx["db_password"] = str(APP_CONFIG.get("password", "") or "")
        ctx["db_database"] = str(APP_CONFIG.get("database", "") or "")
        ctx["db_charset"] = str(APP_CONFIG.get("charset", "cp1251") or "cp1251")
        return TEMPLATES.TemplateResponse(request, "settings.html", ctx)

    @app.post("/settings/folders")
    def settings_folders(request: Request,
                         run_file_directory: str = Form(default=""),
                         options_file_directory: str = Form(default=""),
                         save_to_db: bool = Form(default=False)):
        """Сохраняет папки синхронизации локально (settings.cfg) и в БД.

        В БД значения пишутся в program_options_service (RunFileDirectory /
        OptionsFileDirectory) — их читает и консольная версия; локально —
        зеркало в settings.cfg. Работающему воркеру папки применяются
        сразу, следующий цикл читает новые каталоги.
        """
        require_admin(request)
        run_dir = (run_file_directory or "").strip()
        options_dir = (options_file_directory or "").strip()
        if not run_dir:
            return RedirectResponse(f"/settings?error={quote('Укажите папку данных (RunFileDirectory)')}",
                                    status_code=302)
        if not os.path.isdir(run_dir):
            logger.warning(f"Указанная папка данных не существует: {run_dir} "
                           "(значение всё равно сохранено)")
        updates = {"run_file_directory": run_dir}
        if options_dir:
            updates["options_file_directory"] = options_dir
        if not save_settings_file(_settings_file, updates):
            return RedirectResponse(f"/settings?error={quote('Не удалось записать settings.cfg')}",
                                    status_code=302)
        APP_CONFIG.update(updates)
        notes = ["локально (settings.cfg)"]
        if save_to_db:
            saved_params, failed_params = [], []
            try:
                with db_conn() as conn:
                    options_id = _current_options_id(get_worker(), conn)
                    if options_id is None:
                        return RedirectResponse(
                            f"/settings?error={quote('Не найдена запись program_options_id для этого ПК — в БД не сохранено')}",
                            status_code=302)
                    for param_name, value in (("RunFileDirectory", run_dir),
                                              ("OptionsFileDirectory", options_dir)):
                        if not value:
                            continue
                        if save_program_option(conn, options_id, param_name, value):
                            saved_params.append(param_name)
                        else:
                            failed_params.append(param_name)
            except MySQLError as e:
                return RedirectResponse(
                    f"/settings?error={quote(f'Ошибка БД при сохранении папок: {e}')}",
                    status_code=302)
            if saved_params:
                notes.append("в БД: " + ", ".join(saved_params))
            if failed_params:
                notes.append("НЕ сохранены в БД: " + ", ".join(failed_params))
        worker = get_worker()
        if worker is not None and worker.is_alive():
            worker.apply_folders(run_dir, options_dir or None)
            worker.trigger_now()
        logger.info(f"Настройки папок синхронизации сохранены ({'; '.join(notes)}): "
                    f"данные='{run_dir}', конфигурация='{options_dir or '—'}'")
        return RedirectResponse("/settings?saved=folders", status_code=302)

    @app.post("/settings/db")
    def settings_db(request: Request,
                    host: str = Form(default=""),
                    port: str = Form(default="3306"),
                    user: str = Form(default=""),
                    password: str = Form(default=""),
                    database: str = Form(default=""),
                    charset: str = Form(default="cp1251")):
        """Сохраняет параметры подключения к MySQL (после пробного подключения).

        Новые параметры сначала проверяются реальным подключением — при
        ошибке настройки не сохраняются (нельзя «потерять» доступ).
        Сохраняются локально в settings.cfg; веб-запросы используют их
        сразу (db_conn читает APP_CONFIG), фоновая синхронизация
        перезапускается с новыми параметрами.
        """
        require_admin(request)
        host = (host or "").strip()
        user = (user or "").strip()
        database = (database or "").strip()
        charset = (charset or "cp1251").strip() or "cp1251"
        try:
            port_num = int(str(port).strip())
        except ValueError:
            return RedirectResponse(
                f"/settings?error={quote('Порт должен быть числом (1-65535)')}",
                status_code=302)
        if not (1 <= port_num <= 65535):
            return RedirectResponse(
                f"/settings?error={quote('Порт вне диапазона 1-65535')}",
                status_code=302)
        if not host or not user or not database:
            return RedirectResponse(
                f"/settings?error={quote('Заполните host, user и database')}",
                status_code=302)
        if not password and APP_CONFIG.get("password"):
            # пустое поле пароля = сохранить прежний
            password = str(APP_CONFIG.get("password"))
        try:
            test_conn = mysql.connector.connect(
                host=host, port=port_num, user=user, password=password,
                database=database, charset=charset,
                connection_timeout=_setting_int(APP_CONFIG, "web_db_connect_timeout", 10))
            test_conn.close()
        except MySQLError as e:
            logger.warning(f"Настройки БД не сохранены: подключение с новыми "
                           f"параметрами не удалось: {e}")
            return RedirectResponse(
                f"/settings?error={quote(f'Подключение с новыми параметрами не удалось — настройки не сохранены: {e}')}",
                status_code=302)
        updates = {"host": host, "port": str(port_num), "user": user,
                   "password": password, "database": database, "charset": charset}
        if not save_settings_file(_settings_file, updates):
            return RedirectResponse(f"/settings?error={quote('Не удалось записать settings.cfg')}",
                                    status_code=302)
        APP_CONFIG.update(updates)
        restarted = _restart_worker_if_running()
        logger.info(f"Настройки подключения к БД сохранены"
                    f"{' (синхронизация перезапущена)' if restarted else ''}: "
                    f"{host}:{port_num}/{database}")
        return RedirectResponse("/settings?saved=db", status_code=302)

    def _restart_worker_if_running() -> bool:
        """Перезапускает фоновую синхронизацию с новыми параметрами БД."""
        global _worker
        old = _worker
        if old is None:
            return False
        old.stop()
        if old.is_alive():
            old.join(timeout=60)
        if old.is_alive():
            logger.error("Старый поток синхронизации не завершился за 60 с — "
                         "новый воркер не запускается; изменения применятся "
                         "после перезапуска веб-интерфейса")
            return False
        worker = build_worker(_settings_file)
        _worker = worker
        worker.start()
        return True

    # ------------------------------------------------ скриншоты (камера 1)
    # Портировано с JavaSync_New (страница «Состояние W2200»): таблица
    # камеры, отправка на сервер и последний аннотированный скриншот.
    @app.get("/screen", response_class=HTMLResponse)
    def screen_page(request: Request):
        ctx = base_ctx(request, page="screen")
        worker = get_screen_worker()
        status = worker.status() if worker else None
        # |Set-Actual| и подписи тревог считаем здесь (как w2200Page)
        rows = []
        if status:
            for ch in status.get("chambers") or []:
                diff = "—"
                try:
                    s = float(ch.get("SetTemp"))
                    a = float(ch.get("ActualTemp"))
                    diff = f"{round(abs(s - a), 1):g}"
                except (TypeError, ValueError):
                    pass
                rows.append({
                    "camera": ch.get("Camera", "1"),
                    "status": ch.get("Status", ""),
                    "set": ch.get("Set") or "—",
                    "actual": ch.get("Actual") or "—",
                    "diff": diff,
                    "alarm": ch.get("Alarm", "OK"),
                    "dt": ch.get("DateTime", ""),
                })
        ctx["screen"] = status
        ctx["screen_rows"] = rows
        ctx["shot"] = ({"time": status.get("last_shot_time"),
                        "kb": status.get("last_shot_kb")}
                       if status and status.get("has_shot") else None)
        return TEMPLATES.TemplateResponse(request, "screen.html", ctx)

    @app.get("/screen/shot.png")
    def screen_shot_png():
        """Последний аннотированный скриншот экрана установки (PNG)."""
        worker = get_screen_worker()
        png = worker.get_last_shot() if worker else None
        if not png:
            raise HTTPException(status_code=404,
                                detail="Скриншот ещё не снят: цикл скриншотов не выполнялся")
        return Response(content=png, media_type="image/png",
                        headers={"Cache-Control": "no-store"})

    @app.post("/screen/now")
    async def screen_now(request: Request):
        """Ручной запуск цикла скриншотов (админ)."""
        require_admin(request)
        worker = get_screen_worker()
        if worker is None or not worker.trigger_now():
            raise HTTPException(status_code=409,
                                detail="Цикл скриншотов не запущен "
                                       "(screenshot_enabled=0 или запуск с --no-sync)")
        logger.info("Запуск цикла скриншотов вручную из веб-интерфейса")
        return RedirectResponse("/screen", status_code=302)

    # ---------------------------------------------------------------- файлы
    # Скачивание и загрузка файлов каталога SetupFileDirectory (по образцу
    # страницы «Файлы» JavaSync_New / WebFileTransfer): если каталог задан
    # в настройках программы — файлы можно скачать, Администратор может
    # добавлять файлы (при совпадении имени — перезапись).
    def _files_ext(name: str) -> str:
        i = name.rfind(".")
        return name[i + 1:].strip().lower() if 0 < i < len(name) - 1 else ""

    def _files_ext_allowed(name: str) -> bool:
        return _files_ext(name) in FILES_ALLOWED_EXT

    def _files_ext_list() -> str:
        return ", ".join("." + e for e in sorted(FILES_ALLOWED_EXT))

    def _files_safe_name(name: str | None) -> str | None:
        """Безопасное имя файла: без разделителей пути, «..» и пустоты."""
        if not name:
            return None
        s = name.strip()
        if not s or s in (".", "..") or any(c in s for c in "/\\:\0"):
            return None
        return s

    def _files_mime(name: str) -> str:
        return {
            "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "bmp": "image/bmp", "zip": "application/zip",
            "rar": "application/x-rar-compressed", "7z": "application/x-7z-compressed",
            "xls": "application/vnd.ms-excel",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "txt": "text/plain; charset=utf-8", "log": "text/plain; charset=utf-8",
            "csv": "text/plain; charset=utf-8",
        }.get(_files_ext(name), "application/octet-stream")

    def _files_dir() -> tuple[str | None, str]:
        """Каталог SetupFileDirectory (настройки БД -> settings.cfg -> БД).

        Возвращает (путь, источник). Если каталог не задан в настройках,
        страница «Файлы» сообщает об этом (загрузка/скачивание недоступны).
        """
        for w in (get_worker(), get_screen_worker()):
            if w is not None and w.settings:
                d = str(w.settings.get(FILES_DIR_KEY) or "").strip()
                if d and d != "null":
                    return d, "настройки БД (SetupFileDirectory)"
        d = str(APP_CONFIG.get("setup_file_directory") or "").strip()
        if d:
            return d, "settings.cfg (setup_file_directory)"
        try:
            with db_conn() as conn:
                options_id = _current_options_id(get_worker(), conn)
                if options_id is not None:
                    d = get_program_option(conn, options_id, FILES_DIR_KEY)
                    if d:
                        return d, "настройки БД (SetupFileDirectory)"
        except MySQLError:
            pass
        return None, ""

    @app.get("/files", response_class=HTMLResponse)
    def files_page(request: Request, filter: str = "", offset: int = 0,
                   upmsg: str = ""):
        """Страница «Файлы»: список SetupFileDirectory, скачивание и загрузка."""
        ctx = base_ctx(request, page="files")
        ctx["upmsg"] = upmsg
        ctx["allowed_ext"] = _files_ext_list()
        ctx["max_upload_mb"] = FILES_MAX_UPLOAD_MB
        ctx["dir_title"] = FILES_DIR_TITLE
        ctx["page_size"] = FILES_PAGE_SIZE
        directory, source = _files_dir()
        ctx["directory"] = directory
        ctx["source"] = source
        rows: list[dict] = []
        total = 0
        start = 0
        if directory and os.path.isdir(directory):
            try:
                entries = [e for e in os.scandir(directory) if e.is_file()]
            except OSError as e:
                entries = []
                ctx["error"] = f"Каталог недоступен: {e}"
            entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
            if filter:
                flt = filter.lower()
                entries = [e for e in entries if flt in e.name.lower()]
            total = len(entries)
            start = max(0, min(offset, max(0, total - FILES_PAGE_SIZE)))
            for e in entries[start:start + FILES_PAGE_SIZE]:
                st = e.stat()
                size = st.st_size
                rows.append({
                    "name": e.name,
                    "size_str": (f"{size // 1024} КБ" if size >= 1024
                                 else f"{size} байт"),
                    "mtime": datetime.datetime.fromtimestamp(
                        st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "allowed": _files_ext_allowed(e.name),
                })
        elif directory:
            ctx["error"] = (f"Каталог {FILES_DIR_TITLE} недоступен: {directory}")
        ctx["rows"] = rows
        ctx["total"] = total
        ctx["start"] = start
        ctx["filter"] = filter
        ctx["page_more"] = start + FILES_PAGE_SIZE < total
        return TEMPLATES.TemplateResponse(request, "files.html", ctx)

    @app.get("/files/download")
    def files_download(name: str = ""):
        """Скачивание файла из SetupFileDirectory (белый список расширений)."""
        directory, _ = _files_dir()
        if not directory:
            raise HTTPException(status_code=400,
                                detail=f"Каталог {FILES_DIR_TITLE} не настроен "
                                       f"в настройках программы ({FILES_DIR_KEY})")
        if not os.path.isdir(directory):
            raise HTTPException(status_code=400,
                                detail=f"Каталог {FILES_DIR_TITLE} недоступен: {directory}")
        safe = _files_safe_name(name)
        if not safe:
            raise HTTPException(status_code=400, detail="Некорректное имя файла")
        if not _files_ext_allowed(safe):
            raise HTTPException(status_code=400,
                                detail=f"Расширение файла «{safe}» не входит в список "
                                       f"разрешённых: {_files_ext_list()}")
        path = os.path.join(directory, safe)
        if not os.path.isfile(path):
            raise HTTPException(status_code=404,
                                detail=f"Файл не найден: {safe} "
                                       f"(каталог «{FILES_DIR_TITLE}»)")
        logger.info(f"Скачан файл {safe} из каталога «{FILES_DIR_TITLE}» "
                    f"({os.path.getsize(path)} байт)")
        return FileResponse(path, filename=safe, media_type=_files_mime(safe))

    @app.post("/files/upload")
    async def files_upload(request: Request, file: UploadFile = File(...)):
        """Загрузка файла в SetupFileDirectory (только Администратор).

        При совпадении имени существующий файл перезаписывается; имя
        берётся из multipart-имени (пути отрезаются), расширение — из
        белого списка; максимум FILES_MAX_UPLOAD_MB МБ.
        """
        require_admin(request)
        directory, _ = _files_dir()
        if not directory:
            raise HTTPException(status_code=400,
                                detail=f"Каталог {FILES_DIR_TITLE} не настроен "
                                       f"в настройках программы ({FILES_DIR_KEY})")
        if not os.path.isdir(directory):
            raise HTTPException(status_code=400,
                                detail=f"Каталог {FILES_DIR_TITLE} недоступен: {directory}")
        raw_name = file.filename or ""
        slash = max(raw_name.rfind("/"), raw_name.rfind("\\"))
        if slash >= 0:
            raw_name = raw_name[slash + 1:]
        name = _files_safe_name(raw_name)
        if not name:
            raise HTTPException(status_code=400, detail="Некорректное имя файла")
        if not _files_ext_allowed(name):
            raise HTTPException(status_code=400,
                                detail=f"Расширение «{_files_ext(name)}» не входит "
                                       f"в список разрешённых: {_files_ext_list()}")
        limit = FILES_MAX_UPLOAD_MB * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(status_code=413,
                                detail=f"Файл больше {FILES_MAX_UPLOAD_MB} МБ")
        existed = os.path.isfile(os.path.join(directory, name))
        try:
            with open(os.path.join(directory, name), "wb") as out:
                out.write(data)
        except OSError as e:
            raise HTTPException(status_code=500,
                                detail=f"Ошибка записи файла: {e}") from e
        kb = len(data) // 1024
        logger.info(f"{'Перезаписан' if existed else 'Загружен'} файл {name} "
                    f"({kb} КБ) в каталог «{FILES_DIR_TITLE}»: {directory}")
        return RedirectResponse(
            f"/files?upmsg={quote(f'Файл {name} ({kb} КБ) '
                                 f"{'перезаписан в' if existed else 'записан в'} "
                                 f'каталог «Файлы настройки/профили»: {directory}')}",
            status_code=302)

    return app


def get_worker() -> SyncWorker | None:
    return _worker


def get_screen_worker() -> ScreenShotWorker | None:
    return _screen_worker


def main() -> None:
    global _worker, _screen_worker, _settings_file
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="TCH2200: веб-интерфейс + синхронизация")
    parser.add_argument("--no-sync", action="store_true",
                        help="не запускать фоновую синхронизацию (только веб-интерфейс)")
    parser.add_argument("--no-screenshots", action="store_true",
                        help="не запускать цикл скриншотов (эквивалент screenshot_enabled=0)")
    parser.add_argument("--settings", default="settings.cfg", help="файл настроек")
    args = parser.parse_args()

    _settings_file = args.settings
    config = read_or_create_settings(args.settings)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    # SQL-запросы в консоль до выполнения (диагностика «зависших» запросов)
    sql_logging.set_enabled(get_bool(config, "sql_log_enabled", True))
    mail = init_mail_logger(config, context=f"web {get_local_ip()}")
    if mail is not None:
        # в почту уходят только WARNING/ERROR (app_warning/app_error);
        # INFO-письма — только явные вызовы mail.info(...), иначе каждое
        # сообщение консоли уходит в app_log и мгновенно исчерпывает лимит
        logging.getLogger().addHandler(MailLoggingHandler(mail, level=logging.WARNING))

    # таблицы данных и таблицы пользователей (роли Администратор / Оператор ПСИ)
    try:
        import mysql.connector as _mc
        conn = sql_logging.wrap_connection(
            _mc.connect(host=config["host"], user=config["user"],
                        password=config["password"], database=config["database"],
                        charset=config.get("charset", "cp1251"),
                        port=get_int(config, "port", 3306) or 3306))
        create_mysql_tables_if_not_exist(
            conn, migrate_pk=get_bool(config, "migrate_measurement_pk", False))
        create_config_tables(conn, config["serial"])
        report = auth.ensure_auth_tables(config)
        conn.close()
        if report.get("admin_created"):
            print("⚠ Создан пользователь admin со стандартным паролем — смените его!")
    except MySQLError as e:
        logger.error(f"База данных недоступна при старте: {e} "
                     "(веб-интерфейс запустится, но данные не отобразятся)")
        if mail is not None:
            mail.error("База данных недоступна при старте веб-интерфейса", str(e))

    if not args.no_sync:
        worker = build_worker(args.settings)
        _worker = worker
        worker.start()
        logger.info("Фоновая синхронизация запущена (интервал %s с)", worker.poll_seconds)

    # цикл скриншотов TCH2200 (screen_sync.py): снимок экрана -> анализ
    # камеры 1 -> отдельная папка TCH2200 -> отражение на сервере (MySQL)
    if not args.no_sync and not args.no_screenshots:
        screen_worker = ScreenShotWorker(config, args.settings)
        if screen_worker.enabled:
            _screen_worker = screen_worker
            screen_worker.start()
            logger.info("Цикл скриншотов запущен (интервал %s мин, папка %s)",
                        screen_worker.interval_min, screen_worker.directory)
        else:
            logger.info("Цикл скриншотов отключён (screenshot_enabled=0)")

    host = str(config.get("web_host", "0.0.0.0")).strip() or "0.0.0.0"
    port = get_int(config, "web_port", 8000) or 8000
    lan_ip = get_local_ip()
    print("=" * 60)
    print("TCH2200 веб-интерфейс (FastAPI)")
    print(f"  Локально:   http://127.0.0.1:{port}/")
    print(f"  В сети LAN: http://{lan_ip}:{port}/")
    print("=" * 60)
    if mail is not None:
        mail.info("Запуск веб-интерфейса",
                  f"Адрес: http://{lan_ip}:{port}/\n"
                  f"Синхронизация: {'отключена (--no-sync)' if args.no_sync else 'запущена'}")

    app = create_app(config)
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        if _worker is not None:
            _worker.stop()
        if _screen_worker is not None:
            _screen_worker.stop()
        if mail is not None:
            mail.info("Остановка веб-интерфейса", f"http://{lan_ip}:{port}/ остановлен")
            mail.stop()


if __name__ == "__main__":
    main()
