# Почтовый лог: app_log / app_warning / app_error

Все значимые события приложения отправляются письмами на SMTP-сервер
[P_Mail_Server_console](https://github.com/ShadoVolf/P_Mail_Server_console)
в служебные ящики. Маршрут определяется уровнем:

| Уровень | Ящик | Что попадает |
|---------|------|--------------|
| INFO | `app_log@<mail_domain>` | запуск/остановка службы, **уведомления о новых данных**, входы пользователей, отчёты очистки, штатные записи журнала |
| WARNING | `app_warning@<mail_domain>` | неудачные попытки входа, файлы станка заняты, сбои отдельных каталогов |
| ERROR / CRITICAL | `app_error@<mail_domain>` | недоступен MySQL, ошибки цикла синхронизации, ошибки очистки |

## Формат писем

Письма — стандартные MIME-сообщения (RFC 5322, UTF-8), которые сервер
P_Mail_Server_console сохраняет как `.eml` и разбирает штатным парсером
(`Subject` + первый `text/*`-блок), поэтому тема и тело отображаются
корректно:

```
From:    TCH2200 <tch2200@example.local>
To:      app_log@example.local
Subject: [TCH2200] INFO: Новые данные
Date:    Wed, 16 Dec 2026 12:00:00 +0300
Message-ID: <...@example.local>

Время: 2026-12-16 12:00:00
Уровень: INFO
Источник: TCH2200 (web 192.168.1.10)
-----
Добавлено: measurements: 12, item_run: 2

  МСК-001: измерений 12, резонаторов 2
```

* отправитель — `<mail_from>@<mail_domain>` (настройки `mail_*`);
* получатель — `<app_log|app_warning|app_error>@<mail_domain>`;
* тема — `[TCH2200] <УРОВЕНЬ>: <событие>`;
* записи `logging` (через `MailLoggingHandler` на корневом логгере)
  добавляют к телу модуль/строку и, при исключении, трейсбек (до 4 КБ).

## Создание ящиков на почтовом сервере

Ящики `app_log`, `app_warning`, `app_error` должны существовать. Удобно
скриптом (по образцу системных ящиков `log`/`warnings`/`errors` сервера):

```bash
python tools/register_mailboxes.py --config "C:\P_Mail_Server_console\config.json" --domain example.local
```

Скрипт добавляет ящики в `config.json` сервера (открытые, без пароля) и
зеркалит их в общую таблицу `mail_server_mailboxes`, если включена общая
БД (`DATABASE.enabled`). После запуска перезапустите почтовый сервер или
воспользуйтесь страницей «Ящики» его веб-консоли. При включённом SMTP AUTH
создайте также учётную запись отправителя и укажите её в
`mail_user`/`mail_password`.

## События

| Событие | Уровень | Момент |
|---------|---------|--------|
| Запуск синхронизации / веб-интерфейса | INFO | старт |
| Остановка синхронизации / веб-интерфейса | INFO | завершение |
| **Новые данные** (перечень + таблица по МСК) | INFO | после цикла с добавлениями (`notify_new_data`) |
| Очистка SQLite выполнена | INFO | удалены измерения/запуски/каталоги |
| Очистка SQLite: файлы заняты ПО станка | WARNING | есть `locked_files` |
| Очистка SQLite: ошибки | ERROR | есть `errors` |
| Вход в веб-интерфейс | INFO | успешный логин |
| Неудачная попытка входа | WARNING | неверный логин/пароль |
| Ошибка цикла синхронизации / MySQL недоступен | ERROR | сбой |
| Любая запись `logging` уровня WARNING/ERROR | WARNING/ERROR | автоматически через `MailLoggingHandler` |

## Надёжность

* **Асинхронность**: письма ставятся в очередь (500) и отправляются фоновым
  потоком; SMTP-сбой никогда не блокирует запись измерений — письмо
  теряется со счётчиком `failed` и предупреждением в консоль.
* **Защита от шторма**: не более 30 писем/мин (`max_per_minute`),
  одинаковые сообщения в пределах 60 с (`dedup_seconds`) пропускаются.
* Счётчики (`sent/failed/dropped/deduped`) видны на странице «Обзор»
  и в `GET /api/status` (`mail.stats()`).

## Настройка

Все параметры — `mail_*` в `settings.cfg`
([configuration.md](configuration.md)). Полное отключение: `mail_enabled=0`.

Проверка вручную: запустите службу и выполните на станции
`python -c "import sys; sys.path.insert(0,'.'); from config_loader import read_or_create_settings; from mail_logger import init_mail_logger; m=init_mail_logger(read_or_create_settings('settings.cfg'), context='тест'); m.info('Проверка доставки','Если вы видите это письмо в app_log — маршрут работает'); m.stop()"`
— в ящике `app_log` должно появиться письмо `[TCH2200] INFO: Проверка доставки`.
