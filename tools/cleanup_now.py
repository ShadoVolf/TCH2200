"""Ручная очистка SQLite-данных станка старше N дней.

Обёртка над sqlite_cleanup.main_cli(): читает settings.cfg, получает каталог
данных (RunFileDirectory из MySQL-настроек или --path), выполняет очистку
с подтверждением и обновляет кэш sync_state.json.

Примеры:
    python tools/cleanup_now.py                  # порог из settings.cfg (15 дней)
    python tools/cleanup_now.py --days 30 --yes  # без подтверждения
    python tools/cleanup_now.py --path E:\\ТЧХ2200 --vacuum   # со сжатием файлов
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlite_cleanup import main_cli  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main_cli())
