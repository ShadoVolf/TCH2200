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
                  dedup_seconds=60, max_per_minute=100)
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
