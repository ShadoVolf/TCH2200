# Синхронизация скриншотов TCH2200 (камера 1)

Портировано с JavaSync_New (ветка `web9-w2200-cam2-files-transfer`:
`ScreenShotSync.java`, `W2200ScreenAnalyzer.java`, `WebFileTransfer.java`)
на Python и адаптировано под ПО «ТНХ 2200 v1.0.0» этой установки.

## Что делает цикл

Каждые `ScreenShotIntervalMin` минут (по умолчанию 5) фоновый поток
`ScreenShotWorker` (`screen_sync.py`):

1. снимает полный экран (PIL.ImageGrab);
2. анализирует экран **камеры 1** (на этой установке камера одна):
   * состояние процесса — по зелёной иконке кнопок тулбара:
     зелёный квадрат «Остановить запуск» (x≈250 на экране 1920×1080) —
     процесс идёт («Работаем»); зелёный треугольник «Дополнительный
     запуск» (x≈12) — процесс остановлен («Стоим»);
   * температуры Actual/Set — из статус-бара внизу окна (справа от
     индикатора «Manual»: `<Actual> °C <Set> °C <скорость> °C/мин`),
     шаблонный OCR (таблица глифов `GLYPHS` собрана с реальных
     скриншотов станции);
3. аннотирует скриншот: рамки вокруг индикатора и полей температур,
   подпись «CAMERA 1: Работаем · Set=… · Actual=…»;
4. сохраняет PNG в **отдельную папку TCH2200**
   `TCH2200_<серийный>_<ГГГГММДД>_ЧЧММСС>.png` (у W2200 клиент
   сохраняет `W2200_…`; папка — параметр `ScreenShotDirectory`,
   по умолчанию `screenshots/TCH2200` рядом с программой);
5. пишет серверное отражение в MySQL (как сервлет UploadScreenShot
   у W2200): строку статуса камеры в `tch2200_screen_status` (поля
   Camera/Status/Set/Actual/SetTemp/ActualTemp/Alarm/DateTime — те же,
   что клиент W2200 отправляет на сервер) и последний аннотированный
   скриншот в `tch2200_screen_shot` (PNG, MEDIUMBLOB; одна строка на
   камеру — обновляется); таблицы создаются автоматически;
6. контролирует выход на температуру (только работающая камера):
   `|Set − Actual| > dt` дольше `deltaTime` — WARNING, дольше
   `ErrorTime` — ERROR (почта `app_warning` / `app_error` — как
   `SendError` у JavaSync; повторы не чаще раза в 30 минут);
7. удаляет файлы и строки старше `ScreenShotRetentionDays`.

При недоступности MySQL цикл продолжает работать локально: снимки
сохраняются в папку, страница «Камера» показывает состояние; серверное
отражение возобновляется при восстановлении соединения.

Если ПО «ТНХ 2200» не запущено, снимок всё равно делается, а на сервер
пишется строка статуса `NO DATA`.

## Веб-интерфейс

* **«Камера»** (`/screen`) — таблица камеры (статус Работаем/Стоим,
  Set, Actual, |Set−Actual|, тревога, время), панель «Отправка на
  сервер» и последний аннотированный скриншот; автообновление 30 с;
  кнопка «Снять сейчас» (Администратор, `POST /screen/now`).
* `/screen/shot.png` — последний скриншот (PNG); после перезапуска
  веб-интерфейса берётся из `tch2200_screen_shot`.
* Карточка «Камера (скриншоты)» на «Обзоре», ключ `screen` в
  `/api/status`.
* **«Файлы»** (`/files`) — см. ниже.

## Настройки

Приоритет: настройки БД (`program_options_service`, загружаются по
серийному номеру) → локальное зеркало `settings.cfg` → значение по
умолчанию.

| Параметр БД | settings.cfg | По умолчанию | Назначение |
|---|---|---|---|
| `ScreenShotIntervalMin` | `screenshot_interval_min` | 5 | период цикла, мин |
| `ScreenShotDirectory` | `screenshot_directory` | `screenshots/TCH2200` | папка истории скриншотов (отдельная от W2200) |
| `ScreenShotRetentionDays` | `screenshot_retention_days` | 7 | хранение файлов и строк, дн. (0 — не удалять) |
| `TCH2200TempDT` | `screenshot_temp_dt` | 30 (=3.0 °C) | допуск \|Set−Actual\|, десятые °C |
| `TCH2200WarnTimeMin` | `screenshot_warn_time_min` | 10 | минут вне допуска до WARNING |
| `TCH2200ErrorTimeMin` | `screenshot_error_time_min` | 30 | минут вне допуска до ERROR |
| — | `screenshot_enabled` | 1 | цикл скриншотов вкл/выкл |
| `SetupFileDirectory` | `setup_file_directory` | — | каталог страницы «Файлы» |

Ключ запуска `python webapp.py --no-screenshots` отключает цикл
скриншотов (эквивалент `screenshot_enabled=0`).

## Страница «Файлы» (SetupFileDirectory)

Скачивание и загрузка файлов каталога `SetupFileDirectory` — по образцу
страницы «Файлы» клиента JavaSync_New (`WebFileTransfer.java`):

* каталог берётся из настроек программы (`SetupFileDirectory` из
  `program_options_service` или `setup_file_directory` из
  `settings.cfg`); если не задан — страница сообщает об этом;
* список файлов: имя, размер, время изменения; фильтр по имени,
  50 файлов на страницу;
* скачивание (`GET /files/download?name=…`) — только файлы с
  расширением из белого списка (профили `.qcc/.mct/.mdl/.rpt/.set/…`,
  данные `.mdb/.dat/.csv/.txt/.log`, конфигурации `.db/.xml/.json/.ini/.cfg`,
  архивы `.zip/.rar/.7z`, Excel `.xls/.xlsx`, картинки `.png/.jpg/.jpeg/.bmp`,
  файлы станции `.occ/.acc`); имена с «..» и разделителями пути
  отклоняются;
* загрузка (`POST /files/upload`, только Администратор): файл пишется
  в каталог настроек установки, при совпадении имени — перезапись;
  максимум 50 МБ; загруженный профиль подхватывается ПО станции.

## Таблицы MySQL

```sql
-- история статуса камеры (как w2200-статусы на сервере)
CREATE TABLE IF NOT EXISTS tch2200_screen_status (
    ID INT NOT NULL AUTO_INCREMENT,
    machine_serial VARCHAR(50) NOT NULL,
    Camera INT NOT NULL DEFAULT 1,
    Status VARCHAR(10) NOT NULL,          -- RUN / STOP / NO DATA
    SetVal VARCHAR(16) NULL,              -- текст поля Set (-5.00)
    Actual VARCHAR(16) NULL,
    SetTemp DOUBLE NULL,                  -- число или NULL
    ActualTemp DOUBLE NULL,
    Alarm VARCHAR(10) NOT NULL DEFAULT 'OK',  -- OK / WARNING / ERROR
    DateTime DATETIME NOT NULL,
    ScreenW INT NULL, ScreenH INT NULL,
    FileName VARCHAR(160) NULL,
    IP VARCHAR(45) NULL,
    PRIMARY KEY (ID),
    INDEX idx_serial_dt (machine_serial, DateTime)
) ENGINE=MyISAM DEFAULT CHARSET=cp1251;

-- последний аннотированный скриншот (одна строка на камеру)
CREATE TABLE IF NOT EXISTS tch2200_screen_shot (
    machine_serial VARCHAR(50) NOT NULL,
    Camera INT NOT NULL DEFAULT 1,
    DateTime DATETIME NOT NULL,
    FileName VARCHAR(160) NULL,
    ScreenShot MEDIUMBLOB NULL,
    PRIMARY KEY (machine_serial, Camera)
) ENGINE=MyISAM DEFAULT CHARSET=cp1251;
```

## Тесты

* `tests/test_screen_sync.py` — анализ реальных скриншотов станции
  (синтетические экраны с геометрией и шаблонами глифов станции),
  синтетические экраны, `parse_temp`, контроль температуры, очистка;
* `tests/test_web_files_screen.py` — страницы «Файлы» и «Камера»,
  скачивание/загрузка, права, белые списки.

## Эксплуатация

* Веб-интерфейс должен запускаться на станции с активным рабочим
  столом (скриншот снимает экран интерактивной сессии Windows);
  запуск как служба без доступа к столу даст ошибку снимка — она
  уходит в журнал и почтой (не чаще раза в час).
* Скриншот «ТНХ 2200» в фоне не портит данные: снимок только читает
  экран (Robot/ImageGrab), в ПО станции ничего не отправляется.
* При изменении вида ПО «ТНХ 2200» (другая версия, другой масштаб)
  таблицу глифов `GLYPHS` в `screen_sync.py` нужно пересобрать по
  новому скриншоту (шаблоны цифр статус-бара).
