#!/usr/bin/env python
"""Вечерняя сверка плана звонков: сколько контактов из плана дня Ткачевин набрал, с кем состоялся разговор.

    sudo -u claude .venv/bin/python scripts/call_plan_evening.py            показать (в MAX не отправлять)
    sudo -u claude .venv/bin/python scripts/call_plan_evening.py --apply    отправить в группу MAX «Личный помощник»
    ... --date 2026-11-23 --force                                           за другой день / отправить повторно

План дня — data/call_plan/day_plan_ГГГГММДД.json (его пишет call_plan_day.py). Нет файла на этот день (выходной,
план не собирали) — молча выходим, но с кодом 0: это не поломка. Один день — одно сообщение (data/call_plan/evening_sent.json).
Звонок «по плану» = исходящий Ткачевина за день на любой номер этого контакта. Разговор — от 20 секунд.
Токен бота MAX — из /home/claude/max/.env, номер группы — из /home/claude/assistant/.env (оба читает claude).
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "call_plan"
LOGIN = "ткачевин"
TALK = 20
MAX_LEN = 3800


def d10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def env(path: str) -> dict:
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("\"' ")
    return out


def build(day: str) -> tuple[str, dict] | None:
    f = DATA / f"day_plan_{day.replace('-', '')}.json"
    if not f.exists():
        return None
    plan = json.loads(f.read_text(encoding="utf-8"))
    comp = json.loads((DATA / "company_contacts.json").read_text(encoding="utf-8"))["companies"]
    phones_by_contact = {}
    for co in comp.values():
        for ct in co["contacts"]:
            phones_by_contact[ct["id"]] = {d10(p) for p in ct["phones"] if d10(p)}
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    rows = conn.execute(
        "SELECT client_phone, duration_sec FROM calls WHERE vats_login=? AND direction='out' AND local_date=?",
        (LOGIN, day)).fetchall()
    total_calls = len(rows)
    by_phone: dict[str, list[int]] = {}
    for ph, dur in rows:
        by_phone.setdefault(d10(ph), []).append(dur or 0)
    talked, tried, none = [], [], []
    plan_calls = 0
    for e in plan:
        ph = {d10(e["phone"])} | phones_by_contact.get(str(e.get("contact_id")), set())
        d = [x for p in ph for x in by_phone.get(p, [])]
        plan_calls += len(d)
        label = re.sub(r"\s+", " ", f"{e['company']}, {e['contact']}").replace(" ,", ",").strip(", ")
        if any(x >= TALK for x in d):
            talked.append(label)
        elif d:
            tried.append(f"{label} ({len(d)} поп.)")
        else:
            none.append(label)
    done = len(talked) + len(tried)
    lines = [
        f"План звонков Ткачевина на {date.fromisoformat(day):%d.%m.%Y}: {len(plan)} контактов.",
        f"Набрано {done}: разговор состоялся {len(talked)}, недозвон {len(tried)}. Не набрано {len(none)}.",
        f"Всего его исходящих за день {total_calls}, на номера плана {plan_calls}, мимо плана {total_calls - plan_calls}.",
    ]
    for title, items in (("Разговор состоялся", talked), ("Недозвон (перезвонить)", tried)):
        if items:
            lines += ["", title + ":"] + [f"• {x}" for x in items[:15]]
    if none:
        lines += ["", f"Не набраны ({len(none)}), первые 15:"] + [f"• {x}" for x in none[:15]]
    text = "\n".join(lines)
    return text[:MAX_LEN], {"plan": len(plan), "talked": len(talked), "tried": len(tried), "none": len(none), "total_calls": total_calls, "plan_calls": plan_calls}


def send(text: str) -> str:
    tok = env("/home/claude/max/.env")["MAX_TOKEN"]
    chat = env("/home/claude/assistant/.env")["ASSISTANT_MAX_CHAT_ID"]
    r = httpx.post("https://platform-api2.max.ru/messages", params={"chat_id": chat}, json={"text": text},
                   headers={"Authorization": tok}, timeout=30,
                   verify="/etc/ssl/certs/ca-certificates.crt")   # сертификат Минцифры стоит в системном списке, у certifi его нет
    r.raise_for_status()
    return str(((r.json().get("message") or {}).get("body") or {}).get("mid"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    res = build(a.date)
    if res is None:
        print(f"плана на {a.date} нет")
        if a.apply and date.fromisoformat(a.date).weekday() < 5:   # в рабочий день отсутствие плана — тоже новость, а не тишина
            sent_f = DATA / "evening_sent.json"
            sent = json.loads(sent_f.read_text(encoding="utf-8")) if sent_f.exists() else {}
            if a.date not in sent or a.force:
                mid = send(f"План звонков Ткачевина на {date.fromisoformat(a.date):%d.%m.%Y} не собирали: сверять нечего.")
                sent[a.date] = {"mid": mid, "plan": 0}
                sent_f.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")
                print("отправлено в MAX (плана не было), mid", mid)
        return 0
    text, stat = res
    print(text)
    print(stat)
    if not a.apply:
        return 0
    sent_f = DATA / "evening_sent.json"
    sent = json.loads(sent_f.read_text(encoding="utf-8")) if sent_f.exists() else {}
    if a.date in sent and not a.force:
        print("за этот день уже отправлено")
        return 0
    mid = send(text)
    sent[a.date] = {"mid": mid, **stat}
    sent_f.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")
    print("отправлено в MAX, mid", mid)
    return 0


sys.exit(main())
