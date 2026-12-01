#!/usr/bin/env python
"""Приходы наличных из группы «ЗАЛОГИ 2.0» (Telegram) → таблица zalogi_cash дашборда. ТОЛЬКО ЧТЕНИЕ группы.

    /home/claude/telegram/tools/.venv/bin/python scripts/load_zalogi_cash.py --since 2026-11-16 [--show]

В группу ничего не пишем, не отмечаем прочитанным и не удаляем: читаем историю клиентским API Telegram сессией владельца
(`/home/claude/telegram/tools/session`). Запускать под `claude`.

Как устроена переписка (по неделе 16–23.11.2026): кассир (Никита) пишет «Приход 24 750» или «Получил наличными 20 000»,
менеджер отвечает на это сообщение: «Оплата за …», «Залог за …», «Возврат залога …», с «зак. …» и «исп. …».
Приход без ответа менеджера отмечается «нет пояснения». Вопросы вида «Приход вчера 20000?» не считаются приходом.
Вид у всех строк «Приход наличных» (решение владельца 23.11.2026).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path("/home/claude/telegram/tools")
GROUP = -1001356949772
CASHIER = "никита"            # кто пишет «Приход …» — первое слово имени отправителя
MSK = timezone(timedelta(hours=3))

SCHEMA = """
CREATE TABLE IF NOT EXISTS zalogi_cash (
  msg_id INTEGER PRIMARY KEY, received_at TEXT, amount REAL, kind TEXT DEFAULT 'Приход наличных',
  way TEXT, cashier TEXT, text TEXT, manager TEXT, replied_at TEXT, purpose TEXT, op_type TEXT,
  customer TEXT, executor TEXT, pay_way TEXT, loaded_at TEXT
);
"""
RECEIPT = re.compile(r"^\s*(приход|получил\w*\s+налич\w*|поступил\w*)\D{0,12}?(\d[\d\s]*)\s*(?:р|₽|руб)?\.?\s*$", re.I)


def amount_of(s: str) -> float | None:
    m = RECEIPT.match(s or "")
    if not m or "?" in s:
        return None
    n = re.sub(r"\s", "", m.group(2))
    return float(n) if n.isdigit() and 100 <= float(n) <= 50_000_000 else None


def parse_purpose(text: str) -> dict:
    t = re.sub(r"\s+", " ", text or "").strip()
    low = t.lower()
    op = ("Возврат залога" if low.startswith("возврат") else "Залог" if low.startswith("залог") else "Оплата" if low.startswith("оплата")
          else "Дельта" if low.startswith("дельт") else "")
    cust = re.search(r"(?:зак(?:азчик)?\.?)\s*[:\-]?\s*(.+?)(?=\s*\|?\s*(?:исп(?:олнитель)?\.?\b)|$)", t, re.I)
    exe = re.search(r"(?:исп(?:олнитель)?\.?)\s*[:\-]?\s*(.+)$", t, re.I)
    way = "безнал" if re.search(r"платим в б/?н|\(бн|б/н|бн с ндс", low) else ""
    return {"op": op, "customer": (cust.group(1).strip(" |") if cust else ""), "executor": (exe.group(1).strip(" |") if exe else ""), "pay_way": way}


async def fetch(since: datetime) -> list[dict]:
    from telethon import TelegramClient
    st = json.loads((TOOLS / "state.json").read_text(encoding="utf-8"))
    client = TelegramClient(str(TOOLS / "session"), st["api_id"], st["api_hash"])
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("сессия Telegram не авторизована — нужен вход (adminlog.py вход/код)")
    ent = await client.get_entity(GROUP)
    out = []
    async for m in client.iter_messages(ent, limit=5000):          # только чтение истории
        if m.date < since.astimezone(timezone.utc):
            break
        s = await m.get_sender() if m.sender_id else None
        name = " ".join(x for x in (getattr(s, "first_name", None), getattr(s, "last_name", None)) if x) or getattr(s, "title", "") or ""
        out.append({"id": m.id, "date": m.date.astimezone(MSK).isoformat(), "from": name, "reply_to": m.reply_to.reply_to_msg_id if m.reply_to else None,
                    "text": m.message or ""})
    await client.disconnect()
    out.reverse()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default=(datetime.now(MSK) - timedelta(days=14)).date().isoformat())
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()
    since = datetime.fromisoformat(a.since).replace(tzinfo=MSK)
    msgs = asyncio.run(fetch(since))
    replies: dict[int, list[dict]] = {}
    for m in msgs:
        if m["reply_to"]:
            replies.setdefault(m["reply_to"], []).append(m)
    now = datetime.now(MSK).isoformat(timespec="seconds")
    rows = []
    for m in msgs:
        amt = amount_of(m["text"])
        if amt is None or not m["from"].lower().startswith(CASHIER):
            continue
        rep = [r for r in replies.get(m["id"], []) if not r["from"].lower().startswith(CASHIER)]
        r = rep[0] if rep else None
        p = parse_purpose(r["text"]) if r else {"op": "", "customer": "", "executor": "", "pay_way": ""}
        rows.append((m["id"], m["date"], amt, "Приход наличных", "наличными" if "налич" in m["text"].lower() else "приход",
                     m["from"], m["text"], r["from"] if r else "", r["date"] if r else "", re.sub(r"\s+", " ", r["text"]).strip() if r else "",
                     p["op"], p["customer"], p["executor"], p["pay_way"], now))
    conn = sqlite3.connect(str(ROOT / "data" / "dashboard.db"), timeout=60)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT OR REPLACE INTO zalogi_cash VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    print(f"прочитано сообщений {len(msgs)}, приходов {len(rows)} на {sum(r[2] for r in rows):,.0f} ₽; без пояснения менеджера {sum(1 for r in rows if not r[7])}".replace(",", " "))
    if a.show:
        for r in rows:
            print(r[1][:16].replace("T", " "), f"{r[2]:>9,.0f}".replace(",", " "), "|", r[4], "|", r[7] or "— нет пояснения —", "|", r[10], "|", r[9][:70])
    return 0


sys.exit(main())
