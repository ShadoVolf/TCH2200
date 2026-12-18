"""Тесты почтового журнала (mail_logger) — формат P_Mail_Server_console.

SMTP-отправитель подменяется, проверяются: маршрут уровня -> ящик,
заголовки RFC 5322 (Subject/From/To/Date/Message-ID), тело в UTF-8,
дедупликация одинаковых сообщений и отключённый режим.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mail_logger import MailConfig, MailLogger  # noqa: E402


def make_logger(**overrides) -> MailLogger:
    kwargs = dict(enabled=True, host="127.0.0.1", port=2525,
                  domain="test.local", mail_from="tch2200",
                  dedup_seconds=60, max_per_minute=100,
                  # INFO-письма включены (mail_info_enabled=1): эти тесты
                  # проверяют маршрут/формат/повтор INFO-писем; по умолчанию
                  # (info_enabled=0) в почту уходят только WARNING/ERROR —
                  # это проверяется в tests/test_settings_ui.py
                  info_enabled=True)
    kwargs.update(overrides)
    return MailLogger(MailConfig(**kwargs), context="тест")


def capture(mail: MailLogger, monkeypatch) -> list:
    sent = []
    monkeypatch.setattr(mail, "_smtp_send",
                        lambda msg, box: sent.append((box, msg)))
    return sent


def test_level_routing(tmp_path, monkeypatch):
    mail = make_logger()
    sent = capture(mail, monkeypatch)
    mail.start()
    assert mail.info("Событие", "тело")
    assert mail.warning("Предупреждение", "тело")
    assert mail.error("Ошибка", "тело")
    mail.stop(timeout=5)
    assert [box for box, _ in sent] == ["app_log", "app_warning", "app_error"]


def test_message_format(tmp_path, monkeypatch):
    mail = make_logger()
    sent = capture(mail, monkeypatch)
    mail.start()
    mail.info("Новые данные", "измерений: 5")
    mail.stop(timeout=5)

    box, msg = sent[0]
    assert box == "app_log"
    assert msg["Subject"] == "[TCH2200] INFO: Новые данные"
    assert msg["To"] == "app_log@test.local"
    assert msg["From"] == "TCH2200 <tch2200@test.local>"
    assert msg["Date"]
    assert msg["Message-ID"]
    body = msg.get_content()
    assert "Уровень: INFO" in body
    assert "измерений: 5" in body
    assert msg.get_content_charset() == "utf-8"


def test_notify_new_data(tmp_path, monkeypatch):
    mail = make_logger()
    sent = capture(mail, monkeypatch)
    mail.start()
    mail.notify_new_data("Добавлено: measurements: 12", "  MSK-001: 12 измерений")
    mail.stop(timeout=5)

    box, msg = sent[0]
    assert box == "app_log"
    assert msg["Subject"] == "[TCH2200] INFO: Новые данные"
    body = msg.get_content()
    assert "Добавлено: measurements: 12" in body
    assert "MSK-001: 12 измерений" in body


def test_error_goes_to_app_error(tmp_path, monkeypatch):
    mail = make_logger()
    sent = capture(mail, monkeypatch)
    mail.start()
    mail.error("Ошибка цикла синхронизации", "MySQL недоступен")
    mail.stop(timeout=5)

    box, msg = sent[0]
    assert box == "app_error"
    assert msg["Subject"].startswith("[TCH2200] ERROR:")


def test_dedup_identical_messages():
    mail = make_logger()
    assert mail.log("info", "Одинаково", "тело") is True
    assert mail.log("info", "Одинаково", "тело") is False  # в пределах dedup_seconds


def test_disabled_logger_accepts_nothing():
    mail = make_logger(enabled=False)
    assert mail.log("info", "событие", "тело") is False
    assert mail.stats()["enabled"] is False


def test_failed_letter_is_retried_not_lost(monkeypatch):
    """Сбой SMTP не теряет письмо: оно уходит при восстановлении сервера."""
    mail = make_logger()
    state = {"down": True}
    sent = []

    def flaky_smtp(msg, box):
        if state["down"]:
            raise ConnectionRefusedError("SMTP недоступен")
        sent.append((box, msg))

    monkeypatch.setattr(mail, "_smtp_send", flaky_smtp)
    mail.start()
    assert mail.info("Событие при сбое", "тело")
    import time as _t
    deadline = _t.monotonic() + 5
    while mail.stats()["failed"] < 1 and _t.monotonic() < deadline:
        _t.sleep(0.01)  # ждём первую неудачную попытку отправки
    # письмо ещё не отправлено, но и не потеряно: в retry-буфере
    assert not sent
    assert mail.stats()["pending_retry"] == 1
    assert mail.stats()["failed"] >= 1
    # сервер «ожил» — письмо из retry-буфера должно уйти
    state["down"] = False
    deadline = _t.monotonic() + 5
    while len(sent) < 1 and _t.monotonic() < deadline:
        _t.sleep(0.01)
    assert len(sent) == 1
    assert sent[0][0] == "app_log"
    assert mail.stats()["retried"] == 1
    assert mail.stats()["pending_retry"] == 0
    mail.stop(timeout=5)


def test_retry_buffer_bounded(monkeypatch):
    """Сверх retry_cache письма при длительном сбое теряются (счётчик)."""
    mail = make_logger(retry_cache=2, max_per_minute=1000)

    def always_down(msg, box):
        raise ConnectionRefusedError("SMTP недоступен")

    monkeypatch.setattr(mail, "_smtp_send", always_down)
    mail.start()
    for i in range(5):
        mail.info(f"Событие {i}", "тело")
    import time as _t
    deadline = _t.monotonic() + 5
    while mail.stats()["failed"] < 5 and _t.monotonic() < deadline:
        _t.sleep(0.01)
    # удерживается не больше 2, остальные потеряны
    assert mail.stats()["pending_retry"] == 2
    mail.stop(timeout=5)


def test_smtp_error_logged_once_per_window(monkeypatch, caplog):
    """WARNING о недоступности SMTP пишется один раз за окно, не на каждое письмо."""
    import logging as _logging
    mail = make_logger(retry_log_seconds=300)

    def always_down(msg, box):
        raise ConnectionRefusedError("SMTP недоступен")

    monkeypatch.setattr(mail, "_smtp_send", always_down)
    mail.start()
    with caplog.at_level(_logging.WARNING, logger="mail_logger"):
        for i in range(4):
            mail.info(f"Событие {i}", "тело")
        import time as _t
        deadline = _t.monotonic() + 5
        while mail.stats()["failed"] < 4 and _t.monotonic() < deadline:
            _t.sleep(0.01)
    warnings = [r for r in caplog.records if r.levelno == _logging.WARNING]
    assert len(warnings) == 1  # одно сообщение на все 4 неудачи
    mail.stop(timeout=5)


def test_handler_forwards_warning_and_error_only(monkeypatch):
    """В почту уходят только WARNING/ERROR: INFO-поток консоли (HTTP-лог,
    пошаговый лог входа, SQL-лог) иначе мгновенно исчерпывает лимит писем.
    Служебные INFO и шум mysql.connector не пересылаются вовсе."""
    import logging as _logging
    from mail_logger import MailLoggingHandler
    mail = make_logger()
    accepted = []
    monkeypatch.setattr(mail, "log",
                        lambda level, subject, body="": accepted.append(subject) or True)
    handler = MailLoggingHandler(mail)  # уровень по умолчанию WARNING
    root = _logging.getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(_logging.INFO)  # как в приложении: basicConfig(level=INFO)
    try:
        _logging.getLogger("mysql.connector").warning("plugin failed: x")
        _logging.getLogger("To_msql").info("Таблицы MySQL проверены/созданы.")
        _logging.getLogger("webapp").info("HTTP: GET / — начало запроса")
        _logging.getLogger("webapp").warning("Обзор: ошибка БД за 10292 мс")
        _logging.getLogger("webapp").error("Не удалось переподключиться")
    finally:
        root.setLevel(old_level)
        root.removeHandler(handler)
        handler.close()
    assert accepted == ["Обзор: ошибка БД за 10292 мс", "Не удалось переподключиться"]
