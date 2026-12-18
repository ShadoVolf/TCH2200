"""Регистрация служебных ящиков app_log / app_warning / app_error на
почтовом сервере P_Mail_Server_console.

Ящики создаются по тому же принципу, что и системные log/warnings/errors
почтового сервера (см. mail_server/system_boxes.py проекта P Mail Server):
  1. добавляются в config.json почтового сервера (открытые ящики без пароля);
  2. зеркалируются в общую таблицу mail_server_mailboxes, если включена
     общая БД ( DATABASE.enabled );

После запуска скрипта перезапустите почтовый сервер (или воспользуйтесь
страницей «Ящики» его веб-консоли), чтобы он подхватил конфигурацию.

Использование:
    python tools/register_mailboxes.py --config "C:\\P_Mail_Server_console\\config.json"
    python tools/register_mailboxes.py --config config.json --domain example.local

Домен по умолчанию берётся из MAIL_DOMAIN (.env) либо из первого ящика
config.json.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

BOXES = (
    # (login, func, description) — func совпадает с категориями LLM
    # почтового сервера (report/warning/error), см. mail_server/system_boxes.py
    ("app_log", "log",
     "Штатный журнал приложения TCH2200 Web: новые данные импорта, "
     "запуск/останов импортёра, события веб-интерфейса."),
    ("app_warning", "warning",
     "Предупреждения TCH2200 Web: блокировки SQLite-файлов, пропущенные "
     "дубли измерений, переподключение MySQL."),
    ("app_error", "error",
     "Ошибки TCH2200 Web: недоступная MySQL, отказы циклов импорта, "
     "повреждённые файлы данных."),
)


def ensure_boxes(config_path: Path, domain: str | None,
                 db_url: str | None) -> dict:
    if not config_path.is_file():
        return {"ok": False, "error": f"Файл не найден: {config_path}"}
    raw = json.loads(config_path.read_text(encoding="utf-8"))

    mailboxes = raw.setdefault("mailboxes", [])
    # домен: --domain > домен существующего ящика config.json > example.local
    if not domain:
        domain = next((m.get("domain") for m in mailboxes if m.get("domain")),
                      None) or "example.local"

    added: list[str] = []
    logins = {m.get("login") for m in mailboxes}
    for login, func, description in BOXES:
        if login not in logins:
            mailboxes.append({"login": login, "password": "", "domain": domain})
            added.append(f"{login}@{domain}")

    db_written: list[str] = []
    if db_url:
        try:
            from sqlalchemy import create_engine, text
            engine = create_engine(db_url)
            with engine.begin() as conn:
                for login, func, description in BOXES:
                    conn.execute(text(
                        "INSERT INTO mail_server_mailboxes (login, password, domain, "
                        "func, description) VALUES (:l, '', :d, :f, :desc) "
                        "ON DUPLICATE KEY UPDATE func=VALUES(func), "
                        "description=VALUES(description)"),
                        {"l": login, "d": domain, "f": func, "desc": description})
                    db_written.append(login)
        except Exception as exc:  # noqa: BLE001
            return {"ok": True, "added": added, "db_written": [],
                    "db_note": f"общая БД пропущена ({exc})"}

    tmp = config_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    os_replace(tmp, config_path)
    return {"ok": True, "added": added, "db_written": db_written,
            "domain": domain, "path": str(config_path)}


def os_replace(src: Path, dst: Path) -> None:
    import os
    os.replace(src, dst)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True,
                        help="путь к config.json почтового сервера")
    parser.add_argument("--domain", default=None,
                        help="домен ящиков (по умолчанию из config.json / MAIL_DOMAIN)")
    parser.add_argument("--db-url", default=None,
                        help="URL общей БД (mysql+pymysql://...) для таблицы "
                             "mail_server_mailboxes — опционально")
    args = parser.parse_args()

    domain = args.domain

    result = ensure_boxes(Path(args.config), domain, args.db_url)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("ok"):
        print("\nГотово. Перезапустите P Mail Server, чтобы он создал каталоги "
              "ящиков и начал принимать письма в app_log/app_warning/app_error.")
        return 0
    print("\nНе удалось обработать config.json — проверьте путь.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
