# Конфигурация (settings.cfg)

Все параметры читаются из `settings.cfg` рядом с `webapp.py`/`To_msql.py`.
Файл создаётся автоматически при первом запуске; отсутствующие ключи
добавляются со значениями по умолчанию (`config_loader.DEFAULT_CONFIG`).
Формат — `ключ=значение`, строки с `#` игнорируются, кодировка UTF-8.

## Подключение MySQL

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `host` | `MES1` | адрес сервера MySQL |
| `user` | `xampp` | пользователь БД |
| `password` | — | пароль БД |
| `database` | `coordinator` | имя базы |
| `charset` | `cp1251` | кодировка соединения |
| `port` | `3306` | порт MySQL (задаётся и из вкладки «Настройки» веб-интерфейса) |
| `serial` / `SERIAL` | `004` | серийный номер установки (таблица `machines`) |

## Синхронизация измерений

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `sqlite_timeout` | `3` | сек. ожидания блокировки SQLite (чтение — read-only; запись при очистке) |
| `sync_state_file` | `sync_state.json` | кэш обработанных файлов (путь → [mtime, size, 'ok']) |
| `data_path` | `E:\ТЧХ2200` | запасной каталог данных, если `RunFileDirectory` не задан в MySQL-настройках |
| `run_file_directory` | — | локальное зеркало папки данных (`RunFileDirectory`): используется, если параметра нет в `program_options_service`; пишется вкладкой «Настройки» |
| `options_file_directory` | — | локальное зеркало папки конфигурации (`OptionsFileDirectory`): аналогично |

Интервал цикла берётся из настроек станции в MySQL (параметр `Time`,
сек; по умолчанию 60).

Папки синхронизации меняются во вкладке «Настройки»
([web_interface.md](web_interface.md)) веб-интерфейса: значения
сохраняются и на сервере (`program_options_service` — параметры
`RunFileDirectory` / `OptionsFileDirectory`), и локально в `settings.cfg`
(зеркало `run_file_directory` / `options_file_directory`); применяется
цепочка: значение из БД → локальное зеркало → `data_path` → значение
по умолчанию.

## Веб-интерфейс и общая сеть

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `web_enabled` | `1` | зарезервировано (веб запускается `webapp.py`) |
| `web_host` | `0.0.0.0` | адрес прослушивания; `0.0.0.0` — доступ из LAN |
| `web_port` | `8000` | порт HTTP |
| `web_db_connect_timeout` | `10` | сек. ожидания подключения к MySQL (иначе «Ошибка БД», а не вечная загрузка) |
| `web_lock_wait_timeout` | `10` | сек. ожидания блокировок таблиц в запросах веб-интерфейса |
| `web_stats_timeout` | `30` | сек. лимит длительности COUNT(*) счётчиков «Обзора» (`/api/stats`; на большой таблице выполняется ~14 с) |

## Почтовый лог (P_Mail_Server_console)

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `mail_enabled` | `1` | включить отправку писем |
| `mail_host` | `127.0.0.1` | SMTP-сервер P_Mail_Server_console |
| `mail_port` | `8025` | SMTP-порт |
| `mail_user` | — | учётка для SMTP AUTH (пусто — без AUTH) |
| `mail_password` | — | пароль SMTP AUTH |
| `mail_domain` | `example.local` | домен ящиков: `app_log@<mail_domain>` и т.д. |
| `mail_from` | `tch2200` | локальная часть отправителя: `tch2200@<mail_domain>` |
| `mail_timeout` | `10` | таймаут SMTP, сек |
| `mail_max_per_minute` | `30` | максимум писем в минуту (защита сервера от шторма, сверх — отброс) |
| `mail_retry_cache` | `100` | писем, удерживаемых при сбоях SMTP (потом отброс) |
| `mail_retry_log_seconds` | `300` | период WARNING о недоступности SMTP, сек |
| `mail_info_enabled` | `0` | отправлять INFO-письма (вход, новые данные, запуск/остановка). По умолчанию почта — только предупреждения и ошибки |

Письма уходят в служебные ящики по уровню: WARNING → `app_warning@…`,
ERROR/CRITICAL → `app_error@…`. INFO-письма (вход в веб-интерфейс,
новые данные, запуск/остановка синхронизации) по умолчанию **не
отправляются** — на почтовый сервер уходят только предупреждения и
ошибки; при необходимости INFO включается ключом `mail_info_enabled=1`
(тогда INFO → `app_log@<mail_domain>`). Поток INFO-записей консоли
(HTTP-лог, пошаговый лог входа, SQL-лог) в почту **не** пересылается
никогда — иначе лимит `mail_max_per_minute` исчерпывается на каждом
входе.

## SQL-лог в консоли (диагностика)

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `sql_log_enabled` | `1` | писать каждый SQL-запрос в консоль **до** выполнения |

Каждый запрос MySQL печатается строкой `SQL: …` (logger `sql`) до
выполнения: текст ужимается до одной строки и обрезается до 400 символов,
параметры — до 300; для пакетных вставок печатается число строк
(`executemany × 1000 строк`), сами значения пачки не печатаются.
«Зависший» запрос виден как последняя строка `SQL: …` без завершения
этапа. Логируют все подключения веб-интерфейса, авторизации и синхронизации.

## Авторизация (таблица пользователей MySQL)

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `auth_users_table` | `пользователи` | таблица пользователей (если нет — пробуется `users`) |
| `auth_roles_table` | `users_roles_id` | справочник ролей (колонки ID/Name) |
| `auth_admin_role` | `Администратор` | имя роли с полным доступом |
| `auth_operator_role` | `Оператор ПСИ` | имя роли «только просмотр» |
| `auth_session_hours` | `12` | срок жизни сессии, часов |
| `auth_default_admin_password` | `admin` | пароль auto-созданного `admin` (**сменить!**) |
| `auth_col_login` / `auth_col_password` / `auth_col_role` | авто | имена колонок (подбираются: login/логин/username…, password/пароль…, role/роль…) |

## Очистка SQLite-данных (retention)

| Ключ | По умолчанию | Описание |
|------|--------------|----------|
| `cleanup_enabled` | `1` | включить автоматическую очистку |
| `cleanup_retention_days` | `15` | хранить данные не старше стольких дней |
| `cleanup_interval_hours` | `24` | периодичность очистки, часов (первая — после первого успешного цикла) |
| `cleanup_remove_empty_dirs` | `1` | удалять каталоги партий «N ГГГГ_ММ_ДД МСК» целиком, если все их данные старше порога и синхронизированы |
| `cleanup_vacuum` | `0` | VACUUM после удаления (реально сжимает файлы). Включайте только при остановленном ПО станка — требует эксклюзивную блокировку |

Безопасность очистки (что именно гарантированно не удаляется) описана в
[data_retention.md](data_retention.md).

## Пример рабочего settings.cfg

```ini
SERIAL=004
host=MES1
user=tch2200
password=********
database=coordinator
charset=cp1251
port=3306
serial=004
web_enabled=1
web_host=0.0.0.0
web_port=8000
mail_enabled=1
mail_host=192.168.1.5
mail_port=8025
mail_user=
mail_password=
mail_domain=plant.local
mail_from=tch2200
mail_timeout=10
mail_info_enabled=0
run_file_directory=
options_file_directory=
auth_users_table=пользователи
auth_roles_table=users_roles_id
auth_admin_role=Администратор
auth_operator_role=Оператор ПСИ
auth_session_hours=12
auth_default_admin_password=admin
sqlite_timeout=3
sync_state_file=sync_state.json
cleanup_enabled=1
cleanup_retention_days=15
cleanup_interval_hours=24
cleanup_remove_empty_dirs=1
cleanup_vacuum=0
```

> Не храните рабочий пароль БД в репозитории: `settings.cfg` в проекте —
> пример для локальной станции. Смените учётные данные и не публикуйте их.
