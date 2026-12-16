"""Фоновый поток синхронизации TCH2200 для веб-интерфейса.

Повторяет цикл console-версии (To_msql.main), но:

* работает в отдельном потоке одного процесса с FastAPI;
* ждёт не «прогресс-баром», а Event.wait() — мгновенно реагирует на
  остановку и на ручной запуск синхронизации из веб-интерфейса;
* хранит статус последнего цикла (время, статистика, ошибки) для страницы
  «Обзор» и JSON /api/status;
* сохраняет кэш обработанных файлов (sync_state.json), поэтому каждый
  цикл перечитывает только новые/изменённые item.*.db — задержки записи
  больше не растут с ростом объёма данных.

Console-режим (python To_msql.py) работает параллельно без изменений,
но рекомендуется запускать ровно один экземпляр синхронизации: либо
веб-версию (python webapp.py), либо консольную.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import threading
import time

import mysql.connector
from mysql.connector import Error as MySQLError

from config_loader import get_int, get_local_ip, load_settings, read_or_create_settings
from sync_config import create_config_tables
from To_msql import (create_mysql_tables_if_not_exist, get_machine_id_by_serial,
                     get_machine_ip_by_serial, load_file_state, log_sync,
                     run_migration, save_file_state)
from mail_logger import get_mail_logger

logger = logging.getLogger(__name__)


class SyncWorker(threading.Thread):
    """Поток периодической синхронизации SQLite -> MySQL."""

    def __init__(self, config: dict, settings_file: str = "settings.cfg"):
        super().__init__(name="sync-worker", daemon=True)
        self.config = config
        self.settings_file = settings_file
        self.state_file = str(config.get("sync_state_file", "sync_state.json")).strip() or "sync_state.json"
        self.poll_seconds = get_int(config, "Time", 60) or 60
        self._stop_event = threading.Event()
        self._run_now = threading.Event()
        self.mysql_conn = None
        self.settings: dict = {}
        self._scan_in_progress = False
        self._next_scan_at = 0.0
        # --- статус для веб-интерфейса ---
        self.status_lock = threading.Lock()
        self.started_at = None
        self.last_start: str | None = None
        self.last_finish: str | None = None
        self.last_duration: float | None = None
        self.last_stats: dict = {}
        self.last_error: str | None = None
        self.scan_count = 0
        self.total_measurements = 0
        self.total_runs = 0

    # ------------------------------------------------------------- управление
    def trigger_now(self) -> bool:
        """Запросить немедленный цикл синхронизации (кнопка в веб-UI)."""
        if not self.is_alive():
            return False
        self._run_now.set()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self._run_now.set()

    # ------------------------------------------------------------------ статус
    def status(self) -> dict:
        with self.status_lock:
            return {
                "alive": self.is_alive(),
                "running_now": self._scan_in_progress,
                "poll_seconds": self.poll_seconds,
                "started_at": self.started_at,
                "last_start": self.last_start,
                "last_finish": self.last_finish,
                "last_duration_sec": round(self.last_duration, 1) if self.last_duration else None,
                "last_stats": dict(self.last_stats),
                "last_error": self.last_error,
                "scan_count": self.scan_count,
                "total_measurements": self.total_measurements,
                "total_runs": self.total_runs,
                "next_run_in": self._next_run_in(),
            }

    def _next_run_in(self):
        if not self.is_alive():
            return None
        if self._scan_in_progress:
            return 0
        if self._next_scan_at <= 0:
            return None
        return max(0, int(self._next_scan_at - time.time()))

    # --------------------------------------------------------------------- цикл
    def _connect(self) -> bool:
        sql_config = {k: self.config[k] for k in ["host", "user", "password", "database", "charset"]}
        try:
            self.mysql_conn = mysql.connector.connect(**sql_config)
            logger.info("Соединение с MySQL установлено.")
            return True
        except MySQLError as e:
            logger.error(f"Не удалось подключиться к MySQL: {e}")
            return False

    def _setup(self) -> bool:
        """Подготовка: настройки из БД, machine_id, IP (как в To_msql.main)."""
        try:
            settings = load_settings(self.mysql_conn, self.config["serial"])
            root_path = settings.get("RunFileDirectory")
            if not root_path:
                root_path = self.config.get("data_path", r"E:\ТЧХ2200")
            settings["RunFileDirectory"] = root_path
            self.settings = settings

            machine_id = get_machine_id_by_serial(self.mysql_conn, self.config["serial"])
            if machine_id is None:
                logger.warning(f"Машина с серийным номером {self.config['serial']} "
                               "не найдена в таблице machines. Будет использован ID=0")
                machine_id = 0
            self.settings["_machine_id"] = machine_id

            options_id = settings.get("_options_id")
            ip = settings.get("_ip")
            self.settings["_ip"] = ip

            cursor = self.mysql_conn.cursor()
            cursor.execute("SELECT Type FROM program_options_id WHERE ID = %s", (options_id,))
            row = cursor.fetchone()
            cursor.close()
            self.settings["_type"] = row[0] if row else 0

            machine_ip = get_machine_ip_by_serial(self.mysql_conn, self.config["serial"])
            if not machine_ip:
                machine_ip = ip
                logger.warning(f"IP машины не найден, использую локальный IP {machine_ip}")
            self.settings["_machine_ip"] = machine_ip
            return True
        except Exception as e:  # noqa: BLE001
            logger.error(f"Ошибка при загрузке настроек: {e}")
            return False

    def _cycle(self) -> None:
        """Один цикл синхронизации."""
        mail = get_mail_logger()
        started = time.monotonic()
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.status_lock:
            self.last_start = now_str
            self._scan_in_progress = True
            self.last_error = None
        try:
            if not self.mysql_conn.is_connected():
                logger.warning("Соединение с MySQL потеряно. Переподключение...")
                self.mysql_conn.reconnect()
        except MySQLError as e:
            self._finish_cycle_error(f"MySQL недоступен: {e}")
            return

        file_state = load_file_state(self.state_file)
        try:
            global_stats, msk_stats = run_migration(
                self.mysql_conn, self.settings["RunFileDirectory"],
                self.settings["_options_id"], self.settings["_machine_id"],
                self.settings["_machine_ip"], file_state=file_state)
            save_file_state(self.state_file, file_state)
        except MySQLError as e:
            self._finish_cycle_error(f"Ошибка MySQL: {e}")
            try:
                self.mysql_conn.reconnect()
            except Exception:  # noqa: BLE001
                pass
            return
        except Exception as e:  # noqa: BLE001
            self._finish_cycle_error(f"Неожиданная ошибка: {e}")
            return

        try:
            from sync_config import sync_config_from_sqlite
            sync_config_from_sqlite(self.mysql_conn, self.settings, self.config["serial"])
        except Exception as e:  # noqa: BLE001
            logger.error(f"Ошибка синхронизации конфигурации: {e}")

        total_added = sum(global_stats.values())
        duration = time.monotonic() - started
        finish_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if total_added > 0:
            table_lines = []
            for msk, data in sorted(msk_stats.items()):
                table_lines.append(
                    f"  {msk}: измерений {data.get('measurements', 0)}, "
                    f"резонаторов {data.get('item_run', 0)}")
            summary = ("Добавлено: " + ", ".join(
                f"{k}: {v}" for k, v in global_stats.items() if v))
            text = summary + "\n" + "\n".join(table_lines)
            logger.info(text)
            log_sync(self.mysql_conn, self.settings["_options_id"],
                     self.settings["_type"], summary[:250], self.settings["_ip"])
            # уведомление о новых данных -> app_log
            if mail is not None:
                mail.notify_new_data(summary, "\n".join(table_lines))

        with self.status_lock:
            self.last_finish = finish_str
            self.last_duration = duration
            self.last_stats = {k: v for k, v in global_stats.items() if v}
            self._scan_in_progress = False
            self.scan_count += 1
            self.total_measurements += global_stats.get("measurements", 0)
            self.total_runs += global_stats.get("item_run", 0)
        logger.info(f"Цикл синхронизации завершён за {duration:.1f} с; "
                    f"новых записей: {total_added}")

    def _finish_cycle_error(self, message: str) -> None:
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.status_lock:
            self.last_error = message
            self.last_finish = now_str
            self._scan_in_progress = False
        logger.error(message)
        mail = get_mail_logger()
        if mail is not None:
            mail.error("Ошибка цикла синхронизации", message)

    # -------------------------------------------------------------------- run
    def run(self) -> None:
        mail = get_mail_logger()
        self.started_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not self._connect():
            with self.status_lock:
                self.last_error = "Нет соединения с MySQL"
            return
        create_mysql_tables_if_not_exist(self.mysql_conn)
        create_config_tables(self.mysql_conn, self.config["serial"])
        if not self._setup():
            with self.status_lock:
                self.last_error = "Не удалось загрузить настройки из БД"
            return
        logger.info(f"Старт синхронизации: каталог {self.settings['RunFileDirectory']}, "
                    f"интервал {self.poll_seconds} с")
        if mail is not None:
            mail.info("Запуск синхронизации",
                      f"Серийный номер: {self.config['serial']}\n"
                      f"Каталог данных: {self.settings['RunFileDirectory']}\n"
                      f"Интервал: {self.poll_seconds} с\n"
                      f"IP: {self.settings['_ip']}")

        while not self._stop_event.is_set():
            self._cycle()
            # ожидание: интервал либо сигнал «остановиться/запустить сейчас»
            self._next_scan_at = time.time() + self.poll_seconds
            wake = self._run_now.wait(self.poll_seconds)
            self._run_now.clear()
            if self._stop_event.is_set():
                break
            # если wake=True по trigger_now — сразу новый цикл

        logger.info("Синхронизация остановлена.")
        if mail is not None:
            mail.info("Остановка синхронизации", "Фоновая синхронизация остановлена.")
        try:
            if self.mysql_conn and self.mysql_conn.is_connected():
                self.mysql_conn.close()
        except Exception:  # noqa: BLE001
            pass


def build_worker(settings_file: str = "settings.cfg") -> SyncWorker:
    """Создать SyncWorker из settings.cfg."""
    config = read_or_create_settings(settings_file)
    return SyncWorker(config, settings_file)
