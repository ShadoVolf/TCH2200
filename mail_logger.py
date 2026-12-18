"""Почтовый лог TCH2200: отправка событий в ящики app_log / app_warning / app_error.

Формат писем рассчитан на сервер https://github.com/ShadoVolf/P_Mail_Server_console:

* письма — обычные MIME-сообщения (RFC 822) в кодировке UTF-8; сервер
  сохраняет их как .eml и разбирает стандартным парсером email
  (Subject + первый text/*-блок), поэтому тема и тело заполняются
  корректными заголовками;
* маршрут определяется уровнем события:
      INFO            -> app_log@<домен>     (только при mail_info_enabled=1;
                                               по умолчанию INFO-письма не отправляются)
      WARNING         -> app_warning@<домен> (предупреждения)
      ERROR/CRITICAL  -> app_error@<домен>   (ошибки)
* ящики app_log / app_warning / app_error должны существовать на
  почтовом сервере (см. README, раздел «Почтовый лог»).

Доставка fire-and-forget: очередь ограниченного размера + фоновый поток.
SMTP-сбои никогда не блокируют запись измерений — при недоступности
сервера письма удерживаются в ограниченном буфере и повторяются при
восстановлении связи (сверх буфера — теряются со счётчиком).
Есть защита от шторма: ограничение писем в минуту и пропуск одинаковых
сообщений в пределах dedup_seconds. Служебный шум сторонних библиотек
(mysql.connector и т.п.) почтой не пересылается.
"""
from __future__ import annotations

import hashlib
import logging
import queue
import smtplib
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

logger = logging.getLogger("mail_logger")

# уровень события -> служебный ящик (логин без домена)
LEVEL_BOX = {
    "info": "app_log",
    "warning": "app_warning",
    "error": "app_error",
    "critical": "app_error",
}

#: человекочитаемое имя уровня в теме/теле письма
_LEVEL_TITLE = {
    "info": "INFO",
    "warning": "WARNING",
    "error": "ERROR",
    "critical": "CRITICAL",
}


@dataclass
class MailConfig:
    """Параметры SMTP-сервера P_Mail_Server_console (из settings.cfg)."""
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8025
    user: str = ""            # учётка для SMTP AUTH; пусто = без AUTH
    password: str = ""
    domain: str = "example.local"
    mail_from: str = "tch2200"
    timeout: int = 10
    max_queue: int = 500       # ёмкость очереди (переполнение = отброс)
    dedup_seconds: int = 60    # пропуск одинаковых писем в пределах окна
    max_per_minute: int = 30   # защита почтового сервера от шторма
    retry_cache: int = 100     # писем, удерживаемых при сбоях SMTP
    retry_log_seconds: int = 300  # как часто напоминать о сбоях SMTP
    info_enabled: bool = False  # отправлять INFO-письма (mail_info_enabled)


def mail_config_from_settings(config: dict) -> MailConfig:
    """Собирает MailConfig из словаря settings.cfg (ключи mail_*)."""
    from config_loader import get_bool, get_int

    return MailConfig(
        enabled=get_bool(config, "mail_enabled", False),
        host=str(config.get("mail_host", "127.0.0.1")).strip() or "127.0.0.1",
        port=get_int(config, "mail_port", 8025),
        user=str(config.get("mail_user", "") or "").strip(),
        password=str(config.get("mail_password", "") or ""),
        domain=str(config.get("mail_domain", "example.local")).strip() or "example.local",
        mail_from=str(config.get("mail_from", "tch2200")).strip() or "tch2200",
        timeout=get_int(config, "mail_timeout", 10) or 10,
        max_per_minute=get_int(config, "mail_max_per_minute", 30) or 30,
        retry_cache=get_int(config, "mail_retry_cache", 100) or 100,
        retry_log_seconds=get_int(config, "mail_retry_log_seconds", 300) or 300,
        info_enabled=get_bool(config, "mail_info_enabled", False),
    )


class MailLogger:
    """Асинхронный отправитель лог-писем в служебные ящики."""

    def __init__(self, cfg: MailConfig, *, context: str = ""):
        self.cfg = cfg
        self.context = context or socket.gethostname()[:64]
        self._queue: "queue.Queue[dict | None]" = queue.Queue(maxsize=cfg.max_queue)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._rate: deque[float] = deque()
        self._dedup: dict[str, float] = {}
        self._lock = threading.Lock()
        # письма, не отправленные из-за сбоя SMTP: удерживаются и
        # повторяются, когда сервер снова отвечает (ограничено retry_cache)
        self._retry: deque[dict] = deque(maxlen=cfg.retry_cache)
        self._smtp_down = False          # сервер недоступен (для одного WARNING)
        self._last_smtp_error_log = 0.0  # когда последний раз писали в журнал
        # счётчики для веб-консоли
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.deduped = 0
        self.retried = 0

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if not self.cfg.enabled:
            logger.info("Почтовый лог отключён (mail_enabled=0)")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._sender_loop, name="mail-logger", daemon=True)
        self._thread.start()
        logger.info(f"Почтовый лог включён: {self.cfg.host}:{self.cfg.port} "
                    f"(app_log/app_warning/app_error @ {self.cfg.domain})")

    def stop(self, timeout: float = 15.0) -> None:
        self._stop_event.set()
        self._queue.put(None)  # будим поток для выхода
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def stats(self) -> dict:
        return {
            "enabled": self.cfg.enabled,
            "host": f"{self.cfg.host}:{self.cfg.port}",
            "domain": self.cfg.domain,
            "info_enabled": self.cfg.info_enabled,
            "queued": self._queue.qsize() + len(self._retry),
            "sent": self.sent,
            "failed": self.failed,
            "dropped": self.dropped,
            "deduped": self.deduped,
            "pending_retry": len(self._retry),
            "retried": self.retried,
        }

    # ------------------------------------------------------------- отправка
    def log(self, level: str, subject: str, body: str = "") -> bool:
        """Поставить письмо в очередь; True = принято на доставку."""
        level = str(level or "info").lower()
        if level not in LEVEL_BOX:
            level = "info"
        if not self.cfg.enabled:
            return False
        # на почтовый сервер по умолчанию уходят только предупреждения и
        # ошибки; INFO-письма («Новые данные», вход/запуск/остановка)
        # включаются ключом mail_info_enabled=1
        if level == "info" and not self.cfg.info_enabled:
            return False
        # защита от шторма: не более max_per_minute в минуту
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._rate if now - t < 60.0]
            if len(recent) >= self.cfg.max_per_minute:
                self._rate = recent
                self.dropped += 1
                logger.warning(f"Почтовый лог: лимит {self.cfg.max_per_minute} писем/мин "
                               f"исчерпан, письмо отброшено: {subject[:80]}")
                return False
            recent.append(now)
            self._rate = recent
            # пропуск одинаковых сообщений в пределах dedup_seconds
            key = hashlib.md5(f"{level}|{subject}|{body}".encode("utf-8", "replace")).hexdigest()
            last = self._dedup.get(key)
            if last is not None and now - last < self.cfg.dedup_seconds:
                self.deduped += 1
                return False
            self._dedup[key] = now
        item = {"level": level, "subject": subject.strip() or "(без темы)",
                "body": body, "ts": time.time()}
        try:
            self._queue.put_nowait(item)
            return True
        except queue.Full:
            self.dropped += 1
            logger.warning("Почтовый лог: очередь переполнена, письмо отброшено")
            return False

    def info(self, subject: str, body: str = "") -> bool:
        return self.log("info", subject, body)

    def warning(self, subject: str, body: str = "") -> bool:
        return self.log("warning", subject, body)

    def error(self, subject: str, body: str = "") -> bool:
        return self.log("error", subject, body)

    def notify_new_data(self, summary: str, table_text: str = "") -> bool:
        """Уведомление о новых данных в ящик app_log (INFO).

        Вызывается после успешного цикла синхронизации, когда появились
        новые записи (измерения / запуски / МСК). При mail_info_enabled=0
        (по умолчанию) письмо не отправляется — на почтовый сервер уходят
        только предупреждения и ошибки.
        """
        body = summary
        if table_text:
            body += "\n\n" + table_text
        return self.log("info", "Новые данные", body)

    # ------------------------------------------------------------- внутреннее
    def _build_message(self, item: dict) -> EmailMessage:
        """MIME-письмо в формате, ожидаемом P_Mail_Server_console."""
        level = item["level"]
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["ts"]))
        msg = EmailMessage()
        msg["From"] = f"TCH2200 <{self.cfg.mail_from}@{self.cfg.domain}>"
        msg["To"] = f"{LEVEL_BOX[level]}@{self.cfg.domain}"
        msg["Subject"] = f"[TCH2200] {_LEVEL_TITLE[level]}: {item['subject']}"
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self.cfg.domain)
        body = (
            f"Время: {ts}\n"
            f"Уровень: {_LEVEL_TITLE[level]}\n"
            f"Источник: TCH2200 ({self.context})\n"
            f"-----\n"
            f"{item['body']}\n"
        )
        msg.set_content(body, charset="utf-8")
        return msg

    def _smtp_send(self, msg: EmailMessage, box: str) -> None:
        with smtplib.SMTP(self.cfg.host, self.cfg.port, timeout=self.cfg.timeout) as smtp:
            smtp.ehlo()
            if self.cfg.user:
                smtp.login(self.cfg.user, self.cfg.password)
            smtp.send_message(msg)
        logger.debug(f"Почтовый лог: отправлено в {box}")

    def _note_smtp_error(self, exc: Exception) -> None:
        """Фиксирует сбой SMTP: WARNING в журнал не чаще раза в retry_log_seconds.

        Без этого ограничения каждая неудачная отправка писала своё WARNING
        в журнал — при недоступном/отвергающем AUTH сервере и потоке событий
        журнал заполняется десятками одинаковых строк (и они же улетают
        в почтовый лог, порождая ещё письма).
        """
        now = time.monotonic()
        if self._smtp_down and now - self._last_smtp_error_log < self.cfg.retry_log_seconds:
            return
        self._smtp_down = True
        self._last_smtp_error_log = now
        logger.warning(f"Почтовый лог: SMTP-сервер {self.cfg.host}:{self.cfg.port} "
                       f"недоступен или отвергает письма ({type(exc).__name__}: {exc}); "
                       f"письма удерживаются и будут повторены при восстановлении "
                       f"(не более {self.cfg.retry_cache} шт.)")

    def _note_smtp_ok(self) -> None:
        if self._smtp_down:
            self._smtp_down = False
            logger.info(f"Почтовый лог: SMTP-сервер {self.cfg.host}:{self.cfg.port} "
                        f"снова доступен, доставка возобновлена")

    def _sender_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop_event.is_set():
                    return
                # нет новых писем, но есть задержанные — периодически
                # пробуем их вытолкнуть (сервер мог восстановиться)
                self._drain_retry()
                continue
            if item is None:
                if self._stop_event.is_set():
                    return
                continue
            try:
                msg = self._build_message(item)
                self._smtp_send(msg, LEVEL_BOX[item["level"]])
                self.sent += 1
                self._note_smtp_ok()
            except Exception as e:  # noqa: BLE001
                self.failed += 1
                self._note_smtp_error(e)
                # письмо не теряется: удерживаем и повторим при восстановлении
                self._retry.append(item)
            # сервер ответил — выталкиваем накопившиеся письма (старые вперёд)
            self._drain_retry()

    def _drain_retry(self) -> None:
        """Отправляет задержанные письма, пока сервер отвечает."""
        while self._retry and not self._stop_event.is_set():
            item = self._retry.popleft()
            try:
                msg = self._build_message(item)
                self._smtp_send(msg, LEVEL_BOX[item["level"]])
                self.sent += 1
                self.retried += 1
            except Exception as e:  # noqa: BLE001
                self.failed += 1
                self._note_smtp_error(e)
                self._retry.appendleft(item)
                return  # сервер всё ещё недоступен — не молотим


# --------------------------------------------------------------- singleton
_mail_logger: MailLogger | None = None


def init_mail_logger(config: dict, *, context: str = "") -> MailLogger | None:
    """Создать и запустить глобальный MailLogger из settings.cfg."""
    global _mail_logger
    cfg = mail_config_from_settings(config)
    _mail_logger = MailLogger(cfg, context=context)
    _mail_logger.start()
    return _mail_logger


def get_mail_logger() -> MailLogger | None:
    """Текущий MailLogger или None (до init_mail_logger)."""
    return _mail_logger


class MailLoggingHandler(logging.Handler):
    """Перенаправляет записи logging в почтовый лог по уровню.

    Подключается к корневому logger'у: WARNING -> app_warning,
    ERROR/CRITICAL -> app_error. По умолчанию пересылает только WARNING
    и выше: в журнале консоли десятки INFO-записей на каждый запрос и
    вход (HTTP-лог, пошаговый лог авторизации, SQL-лог) — если зеркалиро-
    вать их в app_log, лимит 30 писем/мин исчерпывается за первый же
    вход и остальные письма отбрасываются. INFO-письма отправляются
    только явными вызовами mail.info(...) — и только при
    mail_info_enabled=1 («Вход в веб-интерфейс», «Новые данные»,
    «Запуск синхронизации» и т.п.).

    События самого mail_logger пропускаются (защита от самозацикливания).
    Служебные сообщения сторонних библиотек (mysql.connector пишет INFO
    о загрузке плагинов авторизации при каждом соединении)
    отфильтровываются: это шум, а не события приложения.
    """

    # логгеры, чьи записи не пересылаются почтой
    _NOISY_LOGGERS = ("mysql.connector", "mail_logger")

    def __init__(self, mail: MailLogger, level: int = logging.WARNING):
        super().__init__(level=level)
        self._mail = mail

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name.startswith(self._NOISY_LOGGERS):
                return  # собственные события и шум сторонних библиотек
            message = record.getMessage()
            if len(message) > 200:
                subject = message[:197] + "..."
            else:
                subject = message
            body = (f"Модуль: {record.module}.{record.funcName}:{record.lineno}\n"
                    f"Logger: {record.name}\n"
                    f"Сообщение: {message}")
            if record.exc_info:
                import traceback
                body += "\n\n" + "".join(traceback.format_exception(*record.exc_info))[-4000:]
            if record.levelno >= logging.ERROR:
                self._mail.error(subject, body)
            elif record.levelno >= logging.WARNING:
                self._mail.warning(subject, body)
            else:
                self._mail.info(subject, body)
        except Exception:  # noqa: BLE001
            self.handleError(record)
