#!/usr/bin/env python
"""Короткое сообщение в Telegram «Сторож звонков»: notify_telegram.py "текст". Для сторожей таймеров и для «закончил — сообщи»."""
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings  # noqa: E402

s = get_settings()
text = " ".join(sys.argv[1:]).strip()
if not (text and s.watchdog_bot_token and s.watchdog_chat_id):
    raise SystemExit("нет текста или не заданы токен и чат")
httpx.post(f"https://api.telegram.org/bot{s.watchdog_bot_token}/sendMessage",
           data={"chat_id": s.watchdog_chat_id, "text": text[:3900], "disable_web_page_preview": "true"}, timeout=15).raise_for_status()
print("отправлено")
