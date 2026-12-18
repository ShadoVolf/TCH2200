"""Общие настройки тестового окружения TCH2200 (репозитарная версия).

Тесты не требуют MySQL и сети: очистка SQLite проверяется на временных
item.*.db, почтовый лог — на подменённом SMTP-отправителе.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
