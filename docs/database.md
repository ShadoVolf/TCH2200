# Данные: SQLite-файлы станка и таблицы MySQL

## Каталог данных станка (RunFileDirectory)

Например `E:\ТЧХ2200`. ПО станции создаёт каталог партий вида
«**N ГГГГ_ММ_ДД ИМЯ_МСК**» (например `7 2026_01_05 МСК-001`) и пишет в него:

* `batch.N.config.db` — параметры партии:

| Таблица | Колонки |
|---------|---------|
| `Batch` | Uid, FileName (SPC), ReferenceFrequency, Power, ReferenceCL, Resistance |

* `item.*.db` — по одному на резонатор/позицию:

| Таблица | Колонки (ключевые) |
|---------|--------------------|
| `Item` | Serial |
| `ItemRun` | Id (PK), BatchUid, StartDate, StopDate, Duration, State, ToleranceId, Tolerance, FileName, ReferenceFrequency, Mode, ReferenceCL, Power, Resistance, ActiveNetwork, PL, Position, ThermalProfileId, ThermalProfileName, PalletName |
| `Measurement` | Id (PK), RunId (→ItemRun.Id), **TimeStamp** («ГГГГ-ММ-ДД ЧЧ:ММ:СС»), Temperature, TemperatureSetPoint, SoakTime, Status, Tolerance, ActualFR, ActualFL, FR, FR_STATUS, FL, FL_STATUS, RR, RL, C0, C1, Q, L, Mode, PL |

Схема `Measurement` зависит от версии ПО станции: новая прошивка пишет
дополнительные колонки с дефисами в именах — `C0-0`, `C0-0_UNIT`,
`C0-0_STATUS`, `C0-1`, `C0-1_UNIT`, `C0C1_UNIT` и т.п. Синхронизация
переносит их как есть: имена экранируются бэктиками
(`To_msql.quote_ident`, без этого MariaDB выдаёт синтаксическую ошибку
1064), а недостающие колонки в `tch2200_measurement_data` добавляются
автоматически (`To_msql.ensure_measurement_columns`) по типу первого
значения (DOUBLE/BIGINT/TEXT/TINYINT).

`TimeStamp`, `StartDate`, `StopDate` — текстовые метки времени; очистка
парсит форматы `YYYY-MM-DD HH:MM:SS[.доли]`, ISO с «T», `ДД.ММ.ГГГГ ЧЧ:ММ`,
`ГГГГ.ММ.ДД ЧЧ:ММ:СС` (`sqlite_cleanup.TIMESTAMP_FORMATS`).

* конфигурационный файл станции (`OptionsFileDirectory` + `ConfigDBFile`,
  по умолчанию `config.db`) — отдельная БД с таблицами `Config`, `Pallet`,
  `Position`, `ThermalProfile`, `ThermalProfileStep`; её содержимое
  синхронизируется в MySQL (`sync_config.py`), но очистка её **не трогает**.

## Таблицы MySQL (база «coordinator»)

Создаются автоматически (`To_msql.create_mysql_tables_if_not_exist`,
`sync_config.create_config_tables`); SQL для ручного создания —
`tools/create_tables.sql`.

### Данные измерений

| Таблица | Ключ уникальности | Назначение |
|---------|--------------------|------------|
| `tch2200_msk_id` | (MSK_NAME, Create_Date, Batch_ID) | партия/МСК: число item-файлов, SPC, опорные частоты/мощности |
| `tch2200_item_run` | (msk_name, batch_id, RunId) | запуски резонаторов (копия ItemRun) |
| `tch2200_measurement_data` | (msk_name, batch_id, RunId, TimeStamp) | все измерения + поля из ItemRun (Position, ThermalProfileName, PalletName, FileName, ReferenceFrequency) |
| `sync_log` | — | журнал циклов синхронизации (страница «Журнал») |
| `files` | ID | файл-выгрузка на каждый запуск: «ИМЯ_МСК_RunId.db» |
| `saunders` | N | реестр выгрузок (имя, размер, станок, дата) |

Вставка — `INSERT IGNORE`, поэтому повторное чтение одного и того же файла
(после сбоя/очистки) не создаёт дубликатов.

Все таблицы данных создаются с движком **MyISAM** (решение эксплуатации
2026-12-17: конвертация в InnoDB отменена — ALTER ENGINE копирует таблицу
целиком под монопольной блокировкой и на это время «вешает» страницы).
Особенность MyISAM: на время вставки/ALTER таблица блокируется целиком,
и SELECT-запросы веб-интерфейса встают в очередь за импортом. Поэтому
запросы веб-интерфейса ограничены таймаутами (`web_db_connect_timeout`,
`web_lock_wait_timeout`, серверные `max_statement_time`/`max_execution_time`,
по умолчанию 10 с) — вместо «вечной» загрузки страница покажет
«Ошибка БД …» с причиной, а импорт продолжится без помех. Автоконвертация
движка при старте отсутствует: `create_mysql_tables_if_not_exist` выполняет
только CREATE TABLE и ALTER TABLE ADD COLUMN.

### Скриншоты и статусы камеры — таблицы W2200 (общие с Main)

Серверное отражение цикла скриншотов (`screen_sync.py`, см.
[screenshots.md](screenshots.md)) с 2026-12-28 пишется в **те же таблицы,
что у установок W2200** (как в JavaSync_New / Main) — одна таблица статусов
и скринов для обоих типов синхронизации; ключ записей — `Program_ID`
(ID из `program_options_id`, как ID клиента JavaSync):

| Таблица | Содержимое |
|---------|------------|
| `w2200_status` | журнал статуса камер (Camera, Status RUN/STOP/NO DATA, Set/Actual, SetTemp/ActualTemp, Alarm, DateTime, ServerTime; Program_ID, IP) — читается модулем «Состояние установки W2200» портала Main (w2200.jsp/w2200Data.jsp) |
| `w2200_screens` | журнал скриншотов: метаданные (FileName, Size, HasWarning/HasError, DateTime, ServerTime); картинки — файлы PNG (у клиента JavaSync — на диске сервера Main, у TCH2200 — локальная папка + `w2200_last_screen`) |
| `w2200_last_screen` | **НОВАЯ**: последний текущий скрин установки (одна строка на Program_ID, обновляется) — название файла (FileName) и картинка (ScreenShot, PNG в MEDIUMBLOB). Пишут ОБА типа синхронизации (JavaSync — через сервлет UploadScreenShot на сервере Main; TCH2200 — напрямую в MySQL); Main отдаёт скрины из этой таблицы (w2200Shot.jsp), а не с диска сервера |

Таблицы создаются автоматически (`screen_sync.build_status_tables`,
CREATE IF NOT EXISTS — совпадают с миграциями Main `sql/2026-12-21_w2200_status_screens.sql`
и `sql/2026-12-28_w2200_last_screen.sql`). Прежние таблицы
`tch2200_screen_status` / `tch2200_screen_shot` больше не пишутся
(старые данные остаются, можно удалить вручную).

### Конфигурация станции

| Таблица | Содержимое |
|---------|------------|
| `tch2200_Config` | PalletId, ThermalProfileId, PalletCount, IsEnabled, Mode, ReferenceCL, PL, UseReferenceCL, UseMode, CalibrationSet |
| `tch2200_Pallet` | паллеты: скорость, позиции, углы |
| `tch2200_Position` | Serial, Batch |
| `tch2200_ThermalProfile` | профили: имя, описание |
| `tch2200_ThermalProfileStep` | шаги профиля: температура, выдержка, скорость |

Ключ всех — (machine_serial, Id); `Id` — VARCHAR(50) для совместимости
с текстовыми идентификаторами SQLite. Синхронизация полная: сравнение
«SQLite ↔ MySQL по Id», лишние в MySQL строки удаляются, изменённые
обновляются.

### Пользователи и роли (вход в веб-интерфейс)

| Таблица | Содержимое |
|---------|------------|
| `пользователи` (или `users`) | Login, Password (открытый текст или hex MD5/SHA-1/SHA-256), Role (id), FullName |
| `users_roles_id` | справочник ролей: ID, Name — «Администратор», «Оператор ПСИ» |

Создаются при первом старте (`auth.ensure_auth_tables`); таблица машин
`machines` (Serial_N, IP, M_Type) должна существовать в базе станции.

## Хранение и очистка

* MySQL — долговременное хранилище: всё, что попало в `tch2200_*`, остаётся
  там независимо от очистки SQLite (очистка удаляет только исходные файлы
  станка). Retention для MySQL-таблиц в этой версии не настраивается.
* SQLite-файлы станка — «буфер»: их удерживают не старше
  `cleanup_retention_days` (15 дней), детали — [data_retention.md](data_retention.md).
* `sync_state.json` — кэш обработки (формат в [architecture.md](architecture.md)).
