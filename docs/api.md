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
  "sessions": {"count": 2}
}
```

Поля `worker.last_stats` — ненулевые счётчики последнего цикла
(`msk_id_inserted`, `item_run`, `measurements`, `files_inserted`,
`saunders_inserted`, `skipped_files`). При `--no-sync` `worker` —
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
`GET /runs`, `GET /msk/{id}`, `GET /log` (`page`) — все требуют сессию;
без неё — `302` на `/login?next=<path>`.

## Коды ошибок

| Код | Где | Значение |
|-----|-----|----------|
| 401 | `/api/*` | нет/просрочена сессия |
| 403 | POST-действия | роль не Администратор |
| 404 | `/msk/{id}` | МСК не найден |
| 409 | `/sync/now`, `/cleanup/now` | воркер синхронизации не запущен |
| 503 | `/measurements/export.csv` | ошибка БД при выгрузке |
