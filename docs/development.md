# Разработка

## Запуск тестов

```bash
python -m pytest tests/ -q
```

Тесты не требуют MySQL, сети и доступа к станции:

* `tests/test_sqlite_cleanup.py` — очистка SQLite на временных
  `item.*.db` той же схемы, что пишет ПО станка (генератор —
  `tests/make_batch.py`): удаление старых измерений/запусков, сохранение
  свежих и нераспознанных дат, пропуск несинхронизированных файлов,
  блокировка базы (EXCLUSIVE-замок), удаление каталогов партий;
  «текущее время» фиксировано аргументом `now=` — тесты детерминированы;
* `tests/test_mail_logger.py` — маршрут уровня → ящик
  (app_log/app_warning/app_error), заголовки RFC 5322, тело UTF-8,
  дедупликация, отключённый режим (SMTP подменяется).

Состав проверки перед коммитом:

```bash
python -m pytest tests/ -q                       # тесты
python -c "import sqlite_cleanup, To_msql, sync_service, webapp"  # импорты
```

## Структура кода

```
webapp.py            маршруты FastAPI, middleware сессий, страница «Обзор»
sync_service.py      SyncWorker: циклы синхронизации, расписание очистки, статус
To_msql.py           скан каталога станка → MySQL; консольный режим; retention
sqlite_cleanup.py    retention-очистка: парсер дат, удаление строк/каталогов, CLI
sync_config.py       конфигурационные таблицы (Config/Pallet/Position/…)
auth.py              сессии, проверка паролей, роли, ensure_auth_tables
mail_logger.py       очередь писем, уровни→ящики, MailLoggingHandler
config_loader.py     settings.cfg + load_settings() из MySQL
tests/               pytest (conftest, make_batch, тесты очистки и почты)
tools/               cleanup_now.py, create_tables.sql, register_mailboxes.py
templates/, static/  Jinja2-шаблоны и CSS веб-интерфейса
```

## Добавление параметра настроек

1. Добавьте ключ со значением по умолчанию в `DEFAULT_CONFIG`
   (`config_loader.py`) — он автоматически появится в `settings.cfg`.
2. Прочитайте в коде через `get_bool/get_int` или `config.get(...)`.
3. Опишите в `docs/configuration.md` и, если влияет на очистку/почту/роли,
   в соответствующем разделе; при необходимости — в `README.md`.

## Соглашения

* язык интерфейса, логов и документации — русский; идентификаторы и ключи
  конфига — латиница;
* запись в SQLite станка допускается **только** через `sqlite_cleanup`
  (синхронизация строго read-only);
* любая массовая операция должна быть устойчива к занятому файлу:
  try/except `sqlite3.Error`, `locked` → пропуск и повтор позже;
* письма — через `mail_logger` (уровень → ящик), а не напрямую SMTP;
* статистика для веб-интерфейса — через `SyncWorker.status()` под
  `status_lock`.

## Ветки

* `morion` — исходная консольная версия;
* `fastapi-web` — веб-интерфейс, исправления записи, почтовый лог, авторизация;
* `docs-cleanup` — полная документация, очистка SQLite старше 15 дней
  (наследует fastapi-web).
