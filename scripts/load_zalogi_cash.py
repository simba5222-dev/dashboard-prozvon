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
RECEIPT2 = re.compile(r"^\s*(\d{1,3}(?:[  ]\d{3})+|\d+)\s*(?:р\b\.?|₽|руб\w*)?\s+приход\b[^\n?]*(?:\n.*)?$", re.I | re.S)      # «11 000 приход» — сумма первой
RECEIPT = re.compile(r"^\s*(приход|получил\w*|поступил\w*)\b[^\d\n?]{0,25}?(\d{1,3}(?:[  ]\d{3})+|\d+)\s*(?:р\b\.?|₽|руб\w*)?(?P<tail>[^\n]*)(?:\n.*)?$", re.I | re.S)


def amount_of(s: str) -> float | None:
    m = RECEIPT.match(s or "")
    if not m and RECEIPT2.match(s or ""):
        class _M:   # приход вида «11 000 приход»: сумма в первой группе
            def group(self, i): return RECEIPT2.match(s).group(1)
        m = _M()
    first = (s or "").split("\n")[0]
    if not m or "?" in first or re.search(r"\bот\s+\d{1,2}\.\d{1,2}", first):    # вопрос «чей приход?» и пересказ старого прихода («Приход 39 200 от 25.09») — не новый приход
        return None
    n = re.sub(r"\s", "", m.group(2))
    return float(n) if n.isdigit() and 100 <= float(n) <= 50_000_000 else None


def parse_purpose(text: str) -> dict:
    t = re.sub(r"\s+", " ", text or "").strip()
    low = re.sub(r"^https?://\S+\s*", "", t.lower())            # ссылка на просьбу может стоять перед словами «Возврат залога»
    op = ("Возврат залога" if re.search(r"возврат", low[:120]) else "Залог" if re.match(r"\W*залог", low)
          else "Дельта" if "дельт" in low[:30]
          else "Оплата" if re.match(r"\W*(?:\d+\w*\s+)?(?:часть\s+|приход\s+)?(?:оплат|доплат|предоплат|работ)", low) else "")
    cust = re.search(r"(?:зак(?:азчик)?\.?)\s*[:\-]?\s*(.+?)(?=\s*\|?\s*(?:исп(?:олнитель)?\.?\b)|$)", t, re.I)
    exe = re.search(r"(?:исп(?:олнитель)?\.?)\s*[:\-]?\s*(.+)$", t, re.I)
    way = "безнал" if re.search(r"платим в б/?н|\(бн|б/н|бн с ндс", low) else ""
    return {"op": op, "customer": (cust.group(1).strip(" |") if cust else ""), "executor": (exe.group(1).strip(" |") if exe else ""), "pay_way": way}


async def fetch(since: datetime) -> tuple[list[dict], dict]:
    from telethon import TelegramClient
    st = json.loads((TOOLS / "state.json").read_text(encoding="utf-8"))
    client = TelegramClient(str(TOOLS / "session"), st["api_id"], st["api_hash"])
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("сессия Telegram не авторизована — нужен вход (adminlog.py вход/код)")
    ent = await client.get_entity(GROUP)
    out = []
    senders: dict[str, dict] = {}                                   # имя из телефонной книги → id и телефон (для имени менеджера как в CRM)
    async for m in client.iter_messages(ent, limit=5000):          # только чтение истории
        if m.date < since.astimezone(timezone.utc):
            break
        s = await m.get_sender() if m.sender_id else None
        name = " ".join(x for x in (getattr(s, "first_name", None), getattr(s, "last_name", None)) if x) or getattr(s, "title", "") or ""
        if name and name not in senders:
            senders[name] = {"user_id": m.sender_id, "phone": getattr(s, "phone", None) or ""}
        out.append({"id": m.id, "date": m.date.astimezone(MSK).isoformat(), "from": name, "reply_to": m.reply_to.reply_to_msg_id if m.reply_to else None,
                    "text": m.message or ""})
    await client.disconnect()
    out.reverse()
    return out, senders


OUT_SCHEMA = """
CREATE TABLE IF NOT EXISTS zalogi_out (
  msg_id INTEGER PRIMARY KEY, requested_at TEXT, manager TEXT, kind TEXT, amount REAL, executor TEXT, phone TEXT, bank TEXT, recipient TEXT,
  about TEXT, text TEXT, confirmed_at TEXT, returned_msg_id INTEGER, returned_at TEXT, returned_amount REAL, loaded_at TEXT, returned_how TEXT
);
"""


def save_outgoing(conn: sqlite3.Connection, msgs: list[dict], now: str) -> int:
    """Просьбы менеджеров выплатить залог/оплату исполнителю, подтверждение кассира («✅») и возвраты залога по ссылке на просьбу."""
    sys.path.insert(0, str(ROOT))
    from app.cash_out import is_confirm, parse_request, ref_msg_id
    conn.executescript(OUT_SCHEMA)
    try:
        conn.execute("ALTER TABLE zalogi_out ADD COLUMN returned_how TEXT")
    except sqlite3.OperationalError:     # колонка уже есть
        pass
    confirm = {}      # номер просьбы → (кто, когда подтвердил): «✅» от кассира; летом подтверждал другой человек, поэтому смотрим на любого, кроме автора просьбы
    for m in msgs:
        if m["reply_to"] and is_confirm(m["text"]):
            confirm.setdefault(m["reply_to"], (m["from"], m["date"]))
    n = 0
    for m in msgs:
        if m["from"].lower().startswith(CASHIER):
            continue
        r = parse_request(m["text"])
        if not r:
            continue
        conn.execute(
            """INSERT INTO zalogi_out (msg_id, requested_at, manager, kind, amount, executor, phone, bank, recipient, about, text, confirmed_at, loaded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(msg_id) DO UPDATE SET kind=excluded.kind, amount=excluded.amount, executor=excluded.executor, phone=excluded.phone,
                 bank=excluded.bank, recipient=excluded.recipient, about=excluded.about, text=excluded.text,
                 confirmed_at=COALESCE(excluded.confirmed_at, zalogi_out.confirmed_at), loaded_at=excluded.loaded_at""",
            (m["id"], m["date"], m["from"], r["kind"], r["amount"], r["executor"], r["phone"], r["bank"], r["recipient"], r["about"], m["text"],
             (confirm.get(m["id"]) or ("", None))[1] if (confirm.get(m["id"]) or ("",))[0] != m["from"] else None, now))
        n += 1
    # возвраты: приход с пояснением «Возврат залога <ссылка на просьбу>» (по всей накопленной таблице, а не только за последние дни)
    for mid, at, amt, purpose in conn.execute("SELECT msg_id, received_at, amount, purpose FROM zalogi_cash WHERE purpose LIKE '%t.me/c/%'").fetchall():
        ref = ref_msg_id(purpose)
        if ref and re.match(r"\s*возврат", purpose, re.I):
            conn.execute("UPDATE zalogi_out SET returned_msg_id=?, returned_at=?, returned_amount=?, returned_how='по ссылке' WHERE msg_id=?", (mid, at, amt, ref))
    # возвраты со ссылкой прямо в сообщениях менеджеров (летом приходы кассир не писал — в таблице приходов их нет)
    for m in msgs:
        if re.search(r"возврат", m["text"] or "", re.I) and not (m["from"] or "").lower().startswith(CASHIER):
            for ref in {int(x) for x in re.findall(r"t\.me/c/\d+/(\d+)", m["text"])}:
                conn.execute("UPDATE zalogi_out SET returned_msg_id=?, returned_at=?, returned_how='по ссылке (сообщение менеджера)' WHERE msg_id=? AND returned_at IS NULL",
                             (m["id"], m["date"], ref))
    # заголовок «Оплата за работу…» — это оплата; но если на просьбу потом ссылается «Возврат залога», значит менеджер называл её залогом
    conn.execute("UPDATE zalogi_out SET kind='Залог исполнителю' WHERE kind='Оплата исполнителю' AND returned_how LIKE 'по ссылке%'")
    # «Оплата за работу… Запрос на отправку залога по данной оплате был <ссылка>» — оплата пришла, залог по ней закрыт
    for m in msgs:
        tx = m["text"] or ""
        if re.match(r"\W*(?:до|пред)?оплат", tx, re.I) and re.search(r"залог", tx, re.I):
            for ref in {int(x) for x in re.findall(r"t\.me/c/\d+/(\d+)", tx)}:
                conn.execute("UPDATE zalogi_out SET returned_msg_id=?, returned_at=?, returned_how='закрыт оплатой' WHERE msg_id=? AND returned_at IS NULL AND kind LIKE 'Залог%'",
                             (m["id"], m["date"], ref))
    # возврат без ссылки («Возврат залога за 2 смены …»): закрываем залог, только если он ровно один — та же сумма, тот же менеджер, отправлен раньше
    used = {r[0] for r in conn.execute("SELECT returned_msg_id FROM zalogi_out WHERE returned_msg_id IS NOT NULL")}
    for mid, at, amt, mgr in conn.execute("SELECT msg_id, received_at, amount, manager FROM zalogi_cash WHERE op_type = 'Возврат залога' AND purpose NOT LIKE '%t.me/c/%' ORDER BY received_at").fetchall():
        if mid in used:
            continue
        cand = conn.execute("""SELECT msg_id FROM zalogi_out WHERE kind LIKE 'Залог%' AND confirmed_at IS NOT NULL AND confirmed_at < ? AND returned_at IS NULL
                               AND amount = ? AND manager = ?""", (at, amt, mgr)).fetchall()
        if len(cand) == 1:
            conn.execute("UPDATE zalogi_out SET returned_msg_id=?, returned_at=?, returned_amount=?, returned_how='по сумме и менеджеру' WHERE msg_id=?", (mid, at, amt, cand[0][0]))
    return n


def save_senders(conn: sqlite3.Connection, senders: dict) -> None:
    """Имя в телефонной книге → телефон → имя менеджера в CRM (`app.cash_names`); страница «Наличные» показывает имя из CRM."""
    sys.path.insert(0, str(ROOT))
    from app.cash_names import resolve
    conn.execute("CREATE TABLE IF NOT EXISTS tg_senders (name TEXT PRIMARY KEY, user_id INTEGER, phone TEXT, crm_name TEXT, seen_at TEXT)")
    managers = [dict(zip(("display_name", "phone", "active", "dept"), r))
                for r in conn.execute("SELECT display_name, phone, active, dept FROM managers")]
    now = datetime.now(MSK).isoformat(timespec="seconds")
    for name, v in senders.items():
        conn.execute("INSERT INTO tg_senders (name, user_id, phone, crm_name, seen_at) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(name) DO UPDATE SET user_id=excluded.user_id, phone=excluded.phone, crm_name=excluded.crm_name, seen_at=excluded.seen_at",
                     (name, v["user_id"], v["phone"], resolve(managers, name, v["phone"]), now))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default=(datetime.now(MSK) - timedelta(days=14)).date().isoformat())
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()
    since = datetime.fromisoformat(a.since).replace(tzinfo=MSK)
    msgs, senders = asyncio.run(fetch(since))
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
    save_senders(conn, senders)
    n_out = save_outgoing(conn, msgs, now)
    conn.commit()
    print(f"прочитано сообщений {len(msgs)}, приходов {len(rows)} на {sum(r[2] for r in rows):,.0f} ₽; без пояснения менеджера {sum(1 for r in rows if not r[7])}; просьб выплатить {n_out}".replace(",", " "))
    if a.show:
        for r in rows:
            print(r[1][:16].replace("T", " "), f"{r[2]:>9,.0f}".replace(",", " "), "|", r[4], "|", r[7] or "— нет пояснения —", "|", r[10], "|", r[9][:70])
    return 0


if __name__ == "__main__":
    sys.exit(main())
