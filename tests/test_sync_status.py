"""Тесты дедлока SyncWorker.status() (зависание «Обзора» после входа).

В эксплуатации 2026-12-17 15:16 «Обзор» зависал после входа: SQL страницы
выполнялся за 8 мс, но строка «Обзор: страница готова» не печаталась
никогда, HTTP-запрос не завершался. Причина: status() захватывал
непереентерабельный threading.Lock (status_lock) и внутри него вызывал
cleanup_status(), который пытался захватить тот же Lock повторно — вечное
взаимное ожидание тем же потоком. Дедлок срабатывал на каждом GET / и
/api/status (воркер есть только в проде: webapp.main(), поэтому тесты
раньше этого не видели).

Тесты не требуют MySQL и не запускают поток синхронизации: проверяется
только то, что status()/cleanup_status() одного потока завершаются.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sync_service import SyncWorker  # noqa: E402

CFG = {"host": "h", "user": "u", "password": "p", "database": "d",
       "charset": "cp1251", "serial": "004",
       "sync_state_file": "sync_state.json"}


def test_status_completes_without_deadlock():
    """status() не должен вечно ждать собственный захват status_lock.

    На коде с threading.Lock этот тест падает по таймауту: status() берёт
    Lock, внутри вызывает cleanup_status() — повторный захват тем же
    потоком вешает поток навсегда.
    """
    worker = SyncWorker(dict(CFG))
    result: dict = {}

    def call():
        result.update(worker.status())

    holder = threading.Thread(target=call, name="status-caller")
    holder.start()
    holder.join(timeout=3.0)
    assert not holder.is_alive(), \
        "status() завис: повторный захват status_lock тем же потоком (дедлок)"
    assert result["alive"] is False
    assert result["cleanup"]["enabled"] is True
    assert "next_run_in" in result and "last_stats" in result


def test_status_and_cleanup_status_same_thread():
    """cleanup_status() и повторные status() одним потоком завершаются."""
    worker = SyncWorker(dict(CFG))
    worker.cleanup_status()
    worker.status()
    worker.status()  # второй вызов тем же потоком — снова вложенный захват
