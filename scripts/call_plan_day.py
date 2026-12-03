#!/usr/bin/env python
"""План звонков на день для Ткачевина: что записать в карточки клиентов в Synergy. СЕЙЧАС ТОЛЬКО СУХОЙ ПРОГОН — в CRM не пишет.

    sudo -u claude .venv/bin/python scripts/call_plan_day.py --date 2026-11-20 --out "/home/agent/mac/Documents/План на 20.11 (сухой прогон).xlsx"

На каждый контакт из data/call_plan/top.json: «План звонка» (custom-30789, дата) и «Шпаргалка к звонку» (custom-30790, текст) —
версия для менеджера из data/call_plan/sheets_mgr.json: без сумм, категории ABC и числа сделок.
Перед записью читаем, что уже лежит в этих полях карточки (чтобы не затирать чужое).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402

DATA = ROOT / "data" / "call_plan"
F_PLAN, F_SHEET = "custom-30789", "custom-30790"
F_WHO = "custom-30812"      # «Кто звонит»: Кудрин / Ткачевин (заведено владельцем 03.12.2026, чтобы два списка не смешивались в фильтре CRM)


def who_of(v) -> str:
    """Поле-список Synergy читается списком ['Кудрин'], пишется строкой."""
    return ", ".join(map(str, v)) if isinstance(v, list) else str(v or "")


def next_workday(today: date) -> date:
    d = today + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def sheet_text(row: dict, x: dict, day: date) -> str:
    """Текст для поля «Шпаргалка к звонку»: коротко, блоками. Без заголовка (поле само так называется), без названия компании,
    имени и телефона — они в карточке. Менеджер читает это за секунды перед звонком."""
    qs = [str(q).strip() for q in (x.get("questions") or []) if str(q).strip()]
    blocks = []
    head = [p.strip().rstrip(".") + "." for p in (x.get("why", ""), x.get("history", "")) if p and p.strip()]
    if head:
        blocks.append("▶ ИСТОРИЯ\n" + "\n".join(head))
    if x.get("opener"):
        blocks.append("▶ НАЧАТЬ\n" + x["opener"].strip())
    if qs:
        blocks.append("▶ СПРОСИТЬ\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1)))
    if x.get("offer"):
        blocks.append("▶ ПРЕДЛОЖИТЬ\n" + x["offer"].strip())
    if x.get("if_no"):
        blocks.append("▶ ЕСЛИ «НЕ НУЖНО»\n" + x["if_no"].strip())
    if x.get("goal"):
        blocks.append("▶ ЦЕЛЬ\n" + x["goal"].strip())
    if x.get("caution"):
        blocks.append("⚠ УЧЕСТЬ\n" + x["caution"].strip())
    return "\n\n".join(blocks)[:3500]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="на какой день план (по умолчанию следующий рабочий)")
    ap.add_argument("--out", help="Excel для владельца со сводкой сухого прогона")
    ap.add_argument("--apply", action="store_true", help="ЗАПИСАТЬ в карточки Synergy (без флага — сухой прогон)")
    ap.add_argument("--only", help="писать только эти номера из плана, через запятую (для пробной записи)")
    ap.add_argument("--dir", help="подкаталог data/call_plan со своим top.json и sheets_mgr.json (например kudrin); по умолчанию список Ткачевина")
    ap.add_argument("--who", choices=["Кудрин", "Ткачевин"], help="значение поля «Кто звонит» для записываемых контактов")
    ap.add_argument("--who-only", action="store_true", help="писать только поле «Кто звонит» (дату и шпаргалку не трогать)")
    args = ap.parse_args()
    global DATA
    if args.dir:
        DATA = DATA / args.dir
    day = date.fromisoformat(args.date) if args.date else next_workday(date.today())
    top = json.loads((DATA / "top.json").read_text(encoding="utf-8"))
    sheets = json.loads((DATA / "sheets_mgr.json").read_text(encoding="utf-8"))
    s = get_settings()
    cl = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token)
    plan = []
    for i, r in enumerate(top, 1):
        x = sheets.get(f"{r['company_id']}:{r['contact_id']}:{r['phone']}")
        item = {"n": i, "company": r["company"], "contact": r["contact"], "phone": r["phone"], "contact_id": r["contact_id"],
                "plan_date": day.isoformat(), "sheet": sheet_text(r, x, day) if x else "", "status": "", "current_plan": "", "current_sheet": "", "current_who": ""}
        if not x:
            item["status"] = "нет шпаргалки"
        elif not r["contact_id"]:
            item["status"] = "нет карточки контакта (только общий номер компании) — записать некуда"
        else:
            try:
                cu = cl.get(f"contacts/{r['contact_id']}")["data"]["attributes"].get("customs") or {}
                item["current_plan"], item["current_sheet"], item["current_who"] = str(cu.get(F_PLAN) or ""), str(cu.get(F_SHEET) or ""), who_of(cu.get(F_WHO))
                item["status"] = "записать" if not item["current_sheet"] and not item["current_plan"] else \
                    f"в карточке уже есть: план «{item['current_plan'][:10]}», шпаргалка {'есть' if item['current_sheet'] else 'пусто'} — будет обновлено"
            except Exception as exc:  # noqa: BLE001
                item["status"] = f"карточку не прочитать: {str(exc)[:60]}"
        plan.append(item)
    if args.apply:
        import sqlite3
        from app.crm_write import CrmWriter
        from app.coach_crm import TABLE
        conn = sqlite3.connect(str(ROOT / "data" / "dashboard.db"), timeout=60)
        conn.execute(TABLE)
        writer = CrmWriter(cl, apply=True)
        only = {int(x) for x in args.only.split(",")} if args.only else None
        done = fail = skipped = 0
        for item in plan:
            if only and item["n"] not in only:
                continue
            if (not item["sheet"] and not args.who_only) or not item["contact_id"]:
                skipped += 1
                continue
            same_plan = item["current_sheet"].strip() == item["sheet"].strip() and item["current_plan"].startswith(item["plan_date"])
            same_who = not args.who or item["current_who"].strip() == args.who
            if (args.who_only and same_who) or (not args.who_only and same_plan and same_who):
                item["status"] = "уже записано"   # идемпотентность: то же самое не пишем повторно
                skipped += 1
                continue
            when = f"{item['plan_date']}T00:00:00.000+03:00"
            customs = {} if args.who_only else {F_PLAN: when, F_SHEET: item["sheet"]}
            if args.who:
                customs[F_WHO] = args.who
            ok = writer.update_contact_customs(item["contact_id"], customs)
            # перечитываем: записалось ли то, что хотели
            back = cl.get(f"contacts/{item['contact_id']}")["data"]["attributes"].get("customs") or {}
            good = ok and (args.who_only or (str(back.get(F_PLAN) or "").startswith(item["plan_date"]) and (back.get(F_SHEET) or "").strip() == item["sheet"].strip())) \
                and (not args.who or who_of(back.get(F_WHO)).strip() == args.who)
            item["status"] = "записано и проверено" if good else f"НЕ ПОДТВЕРЖДЕНО (ok={ok}, план={back.get(F_PLAN)!r}, шпаргалка {len(back.get(F_SHEET) or '')} зн.)"
            if good:
                done += 1
                conn.execute("INSERT OR REPLACE INTO coach_crm_writes VALUES (?,?,?,?,?,?)",
                             ("contact", item["contact_id"], F_PLAN, item["plan_date"], "", date.today().isoformat()))
                conn.commit()
            else:
                fail += 1
            print(f"  №{item['n']} {item['company'][:30]}: {item['status']}")
        print(f"записано {done}, не подтверждено {fail}, пропущено {skipped}")
    out_json = DATA / f"day_plan_{day:%Y%m%d}.json"
    if args.apply and out_json.exists():
        # кого убрали из плана с прошлой сборки (ушёл в исключения, архив и т.п.) — очищаем его поля, чтобы не висели в фильтре
        prev = {p["contact_id"] for p in json.loads(out_json.read_text(encoding="utf-8")) if p.get("contact_id")}
        now_ids = {p["contact_id"] for p in plan if p.get("contact_id")}
        cleared = 0
        for cid in prev - now_ids:
            try:
                cl.patch(f"contacts/{cid}", {"data": {"type": "contacts", "id": str(cid), "attributes": {"customs": ({F_PLAN: None, F_SHEET: ""} | ({F_WHO: None} if args.who else {}))}}})
                cleared += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  не удалось очистить {cid}: {str(exc)[:60]}")
        print(f"убрано из плана, поля очищены: {cleared}")
    out_json.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    print(f"План на {day:%d.%m.%Y}: {len(plan)} контактов; статусы: {dict(Counter(p['status'].split(' —')[0].split(':')[0] for p in plan))}")
    print("записан", out_json)
    if args.out:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        wb = Workbook()
        ws = wb.active
        ws.title = f"План на {day:%d.%m}"
        heads = ["№", "Компания", "Контакт", "Телефон", "ID контакта", "План звонка (будет записано)", "Статус записи", "Шпаргалка (как увидит менеджер)"]
        ws.append(heads)
        for p in plan:
            ws.append([p["n"], p["company"], p["contact"], p["phone"], p["contact_id"], p["plan_date"], p["status"], p["sheet"]])
        F, FB = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
        for c in ws[1]:
            c.font, c.fill = FB, PatternFill("solid", fgColor="DDE6F0")
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.font, c.alignment = F, Alignment(vertical="top", wrap_text=True)
        for col, w in zip("ABCDEFGH", (4, 28, 20, 16, 11, 14, 30, 90)):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        wb.save(args.out)
        print("записан", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
