#!/usr/bin/env python
"""Исполнители и техника, которых нет в базе «Транспорт» CRM: xlsx для владельца.

    /home/claude/dashboard/.venv/bin/python scripts/suppliers_missing_report.py        собрать файл, показать итог

Берём разборы звонков по поиску техники (`search_checks`: отдел продаж и отдел поиска). Исполнитель назвал тип
техники, а у его номера в `transport_cards` нет карточки с этим типом — строка в файле. Строки, которые менеджер уже
занёс (карточка появилась позже), при пересборке пропадают сами: файл каждый раз строится заново из базы.
Статус строки: «исполнителя нет в базе» (у номера нет ни одной карточки) или «нет этого типа» (карточки есть, типа нет).
Файл: data/reports/suppliers_not_in_crm.xlsx. На Mac его копирует dashboard-managers-daily-mac.service.
Каждый звонок-кандидат перепроверяется строгим разбором (модель Claude, режим «собеседник — исполнитель», тип только по словам исполнителя
с цитатой); результат кэшируется в data/reports/supplier_strict_cache.json, повторно модель не зовётся.
Только чтение базы звонков.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import search_calls  # noqa: E402
from app.config import Settings  # noqa: E402
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "reports" / "suppliers_not_in_crm.xlsx"
HEAD = PatternFill("solid", fgColor="2F4B6E")
THIN = Side(style="thin", color="BBBBBB")
BR = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)


def d10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def main() -> int:
    c = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=60)
    c.row_factory = sqlite3.Row
    have = {(r["phone10"], r["type_name"]) for r in c.execute("select phone10,type_name from transport_cards where phone10!=''")}
    phones = {r[0] for r in c.execute("select distinct phone10 from transport_cards where phone10!=''")}
    disp = {r["vats_login"]: r["display_name"].strip() for r in c.execute("select vats_login,display_name from managers")}
    dept = {r["vats_login"]: r["dept"] for r in c.execute("select vats_login,dept from managers")}
    names = {r["phone10"]: r["name"] for r in c.execute("select phone10,name from numbers where name!=''")}
    rows = c.execute(
        "select s.call_uid,s.local_date,s.vats_login,s.phone10,s.contact_name,s.offered,s.prices_json,t.text,k.duration_sec "
        "from search_checks s left join transcripts t on t.call_uid=s.call_uid left join calls k on k.uid=s.call_uid "
        "where s.is_demo=0 and s.offered is not null and s.offered!='[]' order by s.local_date, s.call_uid").fetchall()
    skipped = 0
    settings = Settings()
    cache_f = OUT.parent / "supplier_strict_cache.json"
    cache = json.loads(cache_f.read_text(encoding="utf-8")) if cache_f.exists() else {}
    vocab = search_calls.vocabulary(c)
    found: dict[tuple[str, str], dict] = {}
    asked_model = 0
    for r in rows:
        ph = d10(r["phone10"])
        if len(ph) < 10 or dept.get(r["vats_login"]) not in ("продажи", "поиск"):
            continue
        if search_calls.bogus_transcript(r["text"], r["duration_sec"]):   # эхо подсказки / автоответчик — не разговор
            skipped += 1
            continue
        try:
            cand = [it["type"] for it in json.loads(r["offered"]) if it.get("type") and (ph, it["type"]) not in have]
        except ValueError:
            continue
        if not cand:
            continue
        uid = r["call_uid"]
        if uid not in cache:   # строгая перепроверка: собеседник — исполнитель, тип — по его же словам
            h = search_calls.heard_types(r["text"] or "", vocab, api_key=settings.anthropic_api_key or "", model=settings.anthropic_model,
                                         engine="claude", require_supplier=True)
            cache[uid] = {"has": h.get("has") or [], "prices": h.get("prices") or [], "counterpart": h.get("counterpart", "")}
            asked_model += 1
            cache_f.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        strict = cache[uid]
        prices = {p["type"]: p for p in strict["prices"]}
        for it in strict["has"]:
            t = it.get("type")
            if not t or (ph, t) in have:
                continue
            p = prices.get(t)
            found[(ph, t)] = {   # поздний звонок перекрывает ранний
                "phone": ph, "name": r["contact_name"] or names.get(ph, ""), "type": t, "quote": it.get("quote", ""),
                "status": "нет в базе совсем" if ph not in phones else "нет этого типа в карточке",
                "mgr": disp.get(r["vats_login"], r["vats_login"]), "date": r["local_date"],
                "price": f"{p['amount']:.0f} ₽/{p['unit']}" if p else "", "uid": uid}
    items = sorted(found.values(), key=lambda x: (x["date"], x["phone"]), reverse=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Нет в базе CRM"
    ws["A1"] = "Исполнители и техника, которых нет в базе «Транспорт» (по звонкам поиска техники)"
    ws["A1"].font = Font(name="Arial", size=13, bold=True)
    ws["A2"] = ("Источник — разбор разговоров менеджеров. Строка пропадает сама, когда карточка с этим типом появляется в CRM. "
                "Цитата — слова исполнителя из разговора; по номеру звонка его можно найти в дашборде.")
    ws["A2"].font = Font(name="Arial", size=9, italic=True, color="555555")
    heads = ["Дата звонка", "Телефон", "Контакт", "Тип техники", "Статус", "Слова исполнителя", "Назвал цену", "Менеджер", "№ звонка"]
    for i, h in enumerate(heads, 1):
        x = ws.cell(4, i, h)
        x.font = Font(name="Arial", bold=True, color="FFFFFF", size=10)
        x.fill = HEAD
        x.border = BR
        x.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
    for n, it in enumerate(items, 5):
        vals = [it["date"][8:] + "." + it["date"][5:7], it["phone"], it["name"], it["type"], it["status"], it["quote"], it["price"], it["mgr"], it["uid"]]
        for i, v in enumerate(vals, 1):
            x = ws.cell(n, i, v)
            x.font = Font(name="Arial", size=10)
            x.border = BR
            x.alignment = Alignment(wrap_text=True, vertical="top")
    for col, w in zip("ABCDEFGHI", (11, 14, 24, 26, 22, 42, 16, 24, 11)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A5"
    if items:
        ws.auto_filter.ref = f"A4:I{4 + len(items)}"

    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)
    full = sum(1 for i in items if i["status"].startswith("нет в базе"))
    print(f"перепроверено моделью {asked_model}; отброшено мусорных {skipped}; строк {len(items)} (исполнителя нет совсем: {full}); файл {OUT}")
    return 0


sys.exit(main())
