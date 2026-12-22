# HTTP API

База: `http://<адрес-станции>:<web_port>`. Авторизация — cookie
`tch2200_session` (выдаётся `POST /login`). Открытые эндпоинты:
`/api/health`, `/login`. Документация OpenAPI отключена
(`docs_url=None`) — спецификация здесь.

## GET /api/health

Проверка живости (без авторизации).

```bash
curl -s http://192.168.1.10:8000/api/health
# {"ok": true, "service": "TCH2200 web"}
```

## GET /api/status

Сводный статус (требуется сессия).

```bash
curl -s -b cookies.txt http://192.168.1.10:8000/api/status
```

```json
{
  "worker": {
    "alive": true,
    "running_now": false,
    "poll_seconds": 60,
    "started_at": "2026-12-16 10:00:00",
    "last_start": "2026-12-16 12:00:00",
    "last_finish": "2026-12-16 12:00:03",
    "last_duration_sec": 3.2,
    "last_stats": {"measurements": 12, "item_run": 2},
    "last_error": null,
    "scan_count": 21,
    "total_measurements": 1543,
    "total_runs": 87,
    "next_run_in": 57,
    "cleanup": {
      "enabled": true,
      "retention_days": 15,
      "interval_hours": 24,
      "last": {
        "at": "2026-12-16 04:00:05",
        "duration_sec": 1.8,
        "stats": {"scanned_dirs": 9, "files_checked": 24,
                  "measurements_deleted": 3312, "runs_deleted": 41,
                  "dirs_removed": ["1 2026_11_01 МСК-001"]}
      },
      "next_in_sec": 57000
    }
  },
  "mail": {"enabled": true, "host": "127.0.0.1:8025",
           "domain": "example.local", "queued": 0, "sent": 42,
           "failed": 0, "dropped": 0, "deduped": 3},
  "screen": {
    "alive": true, "running_now": false, "interval_min": 5,
    "directory": "screenshots/TCH2200", "retention_days": 7,
    "last_cycle": "22.12.26 12:00:03",
    "chambers": [{"Camera": "1", "Status": "RUN", "Set": "-5.00",
                   "Actual": "-4.99", "SetTemp": -5.0, "ActualTemp": -4.99,
                   "Alarm": "OK", "DateTime": "22.12.26 12:00:03"}],
    "has_shot": true, "last_shot_time": "22.12.26 12:00:03",
    "last_shot_kb": 214, "last_status_note": "отправлено (камера 1: RUN)",
    "last_shot_note": "отправлен (214 КБ)", "last_error": null,
    "cycle_count": 42, "next_run_in": 237
  },
  "sessions": {"count": 2}
}
```

Поля `worker.last_stats` — ненулевые счётчики последнего цикла
(`msk_id_inserted`, `item_run`, `measurements`, `files_inserted`,
`saunders_inserted`, `skipped_files`). При `--no-sync` `worker` —
`{"alive": false}`. Раздел `screen` — статус цикла скриншотов
(`screen_sync.py`, см. [docs/screenshots.md](screenshots.md)); при
отключённом цикле (`--no-screenshots` / `screenshot_enabled=0`) —
`{"alive": false}`.

## POST /sync/now

Немедленный цикл синхронизации. **Только Администратор** (иначе `403`).

```bash
curl -s -b cookies.txt -X POST http://192.168.1.10:8000/sync/now -o /dev/null -w "%{http_code}"
# 302 (редирект на «Обзор»)
```

| Код | Причина |
|-----|---------|
| 302 | принято, цикл запустится сразу |
| 403 | не администратор |
| 409 | фоновая синхронизация не запущена (`--no-sync`) |

## POST /screen/now

Немедленный цикл скриншотов. **Только Администратор** (иначе `403`).

```bash
curl -s -b cookies.txt -X POST http://192.168.1.10:8000/screen/now -o /dev/null -w "%{http_code}"
# 302 (редирект на «Камера»)
```

| Код | Причина |
|-----|---------|
| 302 | принято, цикл скриншотов запустится сразу |
| 403 | не администратор |
| 409 | цикл скриншотов не запущен (`--no-screenshots` / `screenshot_enabled=0`) |

## GET /screen/shot.png

Последний аннотированный скриншот экрана установки (PNG, без кэша;
после перезапуска веб-интерфейса берётся из MySQL `tch2200_screen_shot`).

```bash
curl -s -b cookies.txt http://192.168.1.10:8000/screen/shot.png -o shot.png
```

| Код | Причина |
|-----|---------|
| 200 | PNG-файл |
| 404 | скриншот ещё не снят |

## POST /cleanup/now

Немедленная очистка SQLite-данных старше `cleanup_retention_days`.
**Только Администратор.**

```bash
curl -s -b cookies.txt -X POST http://192.168.1.10:8000/cleanup/now -o /dev/null -w "%{http_code}"
```

| Код | Причина |
|-----|---------|
| 302 | принято; очистка выполнится в ближайшем цикле воркера, результат — на «Обзоре» и в почте |
| 403 | не администратор |
| 409 | воркер не запущен (`--no-sync`) — используйте `tools/cleanup_now.py` |

## POST /login / GET /logout

```bash
# вход (форма), cookie сохраняется для дальнейших запросов
curl -s -c cookies.txt -X POST http://192.168.1.10:8000/login \
     -d "username=admin&password=admin&next=/" -o /dev/null -w "%{http_code}\n"
# выход
curl -s -b cookies.txt http://192.168.1.10:8000/logout -o /dev/null -w "%{http_code}\n"
```

Неуспешный вход — редирект на `/login?error=…`; при превышении лимита
попыток — сообщение «Слишком много попыток входа».

## HTML-страницы

`GET /` (Обзор), `GET /measurements` (параметры `msk`, `batch`, `run`,
`date_from`, `date_to`, `page`, `per_page`),
`GET /measurements/export.csv` (те же фильтры),
`GET /runs`, `GET /msk/{id}`, `GET /log` (`page`),
`GET /screen` (Камера: `screen_sync.py`),
`GET /files` (Файлы `SetupFileDirectory`: `filter`, `offset`, `upmsg`),
`GET /files/download?name=<имя>` — все требуют сессию;
без неё — `302` на `/login?next=<path>`.

## Коды ошибок

| Код | Где | Значение |
|-----|-----|----------|
| 401 | `/api/*` | нет/просрочена сессия |
| 403 | POST-действия | роль не Администратор |
| 404 | `/msk/{id}` | МСК не найден |
| 409 | `/sync/now`, `/cleanup/now` | воркер синхронизации не запущен |
| 503 | `/measurements/export.csv` | ошибка БД при выгрузке |
