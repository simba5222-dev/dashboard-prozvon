#!/usr/bin/env python
"""Обновляет кэш сделок CRM для страницы «Мотивация» (только чтение). Таймер dashboard-motivation, раз в 3 часа."""
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import motivation  # noqa: E402
from app.config import get_settings  # noqa: E402

since = (date.today() - timedelta(days=75)).isoformat()
print("сделок в кэше:", motivation.refresh_deals(get_settings(), since))
