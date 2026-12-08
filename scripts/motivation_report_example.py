#!/usr/bin/env python
"""Пример отчёта по мотивации менеджера (Ткачевин) за недели с 16.11.2026: факты из нашей базы + расчёт бонуса по формулам.

    sudo -u claude .venv/bin/python scripts/motivation_report_example.py --login ткачевин --out data/motivation_tkachevin.xlsx

Факты — звонки, разбор разговоров (coach_calls), заявки по звонкам, планы из CRM. Ставка, маржа и пороги — ПРИМЕРНЫЕ (жёлтые ячейки), владелец меняет их сам: бонус пересчитается.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter as L

ROOT = Path(__file__).resolve().parents[1]
FONT = "Arial"
HEAD = PatternFill("solid", fgColor="1F3A4D")
INPUT = PatternFill("solid", fgColor="FFF2CC")
GOOD = PatternFill("solid", fgColor="E2F0D9")
BAD = PatternFill("solid", fgColor="F8D7DA")
thin = Side(style="thin", color="BBBBBB")
BOX = Border(left=thin, right=thin, top=thin, bottom=thin)


def d10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def week_label(d: date) -> str:
    mon = d - timedelta(days=d.weekday())
    fri = mon + timedelta(days=4)
    return f"{mon:%d.%m}–{fri:%d.%m}"


def collect(conn, login: str, since: str):
    days = defaultdict(dict)
    for r in conn.execute("""SELECT local_date d, SUM(direction='out') o, SUM(direction='out' AND duration_sec>=20) t,
        ROUND(SUM(CASE WHEN direction='out' AND duration_sec>=20 THEN duration_sec END)/60.0) m FROM calls
        WHERE vats_login=? AND local_date>=? GROUP BY 1 HAVING o>0 ORDER BY 1""", (login, since)):
        days[r["d"]].update(out=r["o"], talks=r["t"] or 0, mins=r["m"] or 0)
    sk = defaultdict(lambda: defaultdict(list))
    for r in conn.execute("SELECT local_date, result_json FROM coach_calls WHERE vats_login=? AND local_date>=?", (login, since)):
        a = json.loads(r["result_json"])
        if not a.get("relevant"):
            continue
        d = days[r["local_date"]]
        d["rel"] = d.get("rel", 0) + 1
        oc = a.get("outcome") or ""
        key = {"договорились": "agree", "перезвон назначен": "callback", "отказ": "refuse", "не решено": "open"}.get(oc)
        if key:
            d[key] = d.get(key, 0) + 1
        d["lost"] = d.get("lost", 0) + bool(a.get("lost_chance"))
        d["need"] = d.get("need", 0) + bool(a.get("new_need"))
        d["obj"] = d.get("obj", 0) + bool(a.get("objects"))
        d["owner"] = d.get("owner", 0) + bool(a.get("needs_owner"))
        for k in ("next_step", "objects", "decision"):
            v = (a.get("skills") or {}).get(k)
            if v is not None:
                sk[r["local_date"]][k].append(v)
    for dt, m in sk.items():
        for k, v in m.items():
            days[dt]["sk_" + k] = round(sum(v) / len(v), 2)
    for r in conn.execute("""SELECT k.local_date d, COUNT(DISTINCT o.order_id) n FROM call_orders o JOIN calls k ON k.uid=o.call_uid
        WHERE k.vats_login=? AND k.local_date>=? GROUP BY 1""", (login, since)):
        days[r["d"]]["orders"] = r["n"]
    for f in (ROOT / "data" / "call_plan").glob("day_plan_*.json"):
        dt = f"{f.stem[9:13]}-{f.stem[13:15]}-{f.stem[15:17]}"
        if dt not in days:
            continue
        plan = json.loads(f.read_text(encoding="utf-8"))
        ph = {d10(p["phone"]) for p in plan if p.get("phone")}
        dialed = {d10(r[0]) for r in conn.execute("SELECT client_phone FROM calls WHERE vats_login=? AND local_date=? AND direction='out'", (login, dt))}
        talked = {d10(r[0]) for r in conn.execute("SELECT client_phone FROM calls WHERE vats_login=? AND local_date=? AND direction='out' AND duration_sec>=20", (login, dt))}
        days[dt].update(plan=len(plan), dialed=len(ph & dialed), ptalk=len(ph & talked))
    return dict(sorted(days.items()))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", default="ткачевин")
    ap.add_argument("--since", default="2026-11-16")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    name = conn.execute("SELECT display_name FROM managers WHERE vats_login=?", (a.login,)).fetchone()[0]
    days = collect(conn, a.login, a.since)
    wb = Workbook()

    def style_head(ws, row, ncol):
        for c in range(1, ncol + 1):
            x = ws.cell(row, c)
            x.font, x.fill, x.border = Font(name=FONT, bold=True, color="FFFFFF"), HEAD, BOX
            x.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")

    # ── Лист «По дням»
    wd = wb.active
    wd.title = "По дням"
    cols = ["Дата", "Неделя", "Исходящих", "Разговоров от 20 с", "Минут разговоров", "Разобрано по делу", "Договорились", "Перезвон назначен", "Отказ", "Не решено",
            "Упущено шансов", "Новых потребностей", "Узнали объекты", "Подключить руководителя", "Заявок по звонкам", "В плане контактов", "Набрано из плана",
            "Балл «следующий шаг» (0–2)", "Балл «объекты» (0–2)", "Балл «кто решает» (0–2)"]
    keys = [None, None, "out", "talks", "mins", "rel", "agree", "callback", "refuse", "open", "lost", "need", "obj", "owner", "orders", "plan", "dialed", "sk_next_step", "sk_objects", "sk_decision"]
    for i, h in enumerate(cols, 1):
        wd.cell(1, i, h)
    style_head(wd, 1, len(cols))
    wd.row_dimensions[1].height = 48
    for r, (dt, v) in enumerate(days.items(), 2):
        d = date.fromisoformat(dt)
        wd.cell(r, 1, d).number_format = "DD.MM.YYYY"
        wd.cell(r, 2, week_label(d))
        for c, k in enumerate(keys[2:], 3):
            val = v.get(k)
            if val is None and k in ("out", "talks", "mins"):
                val = 0
            if val is not None:
                wd.cell(r, c, val)
        for c in range(1, len(cols) + 1):
            wd.cell(r, c).font, wd.cell(r, c).border = Font(name=FONT), BOX
    last = len(days) + 1
    wd.freeze_panes = "C2"
    for i, w in enumerate([12, 14] + [13] * (len(cols) - 2), 1):
        wd.column_dimensions[L(i)].width = w

    # ── Лист «Сводка недели»
    ws = wb.create_sheet("Сводка недели", 0)
    weeks = list(dict.fromkeys(week_label(date.fromisoformat(d)) for d in days))
    ws["A1"] = f"{name}: сводка по неделям (пример отчёта по мотивации)"
    ws["A1"].font = Font(name=FONT, bold=True, size=14)
    ws["A2"] = "Факты из нашей базы звонков и разбора разговоров. Недели без отчёта о разборе отмечены в листе «Допущения»."
    ws["A2"].font = Font(name=FONT, italic=True, color="666666")
    heads = ["Неделя", "Рабочих дней", "Исходящих", "Разговоров от 20 с", "Разговоров в день", "Минут в день", "Набрано из плана, %", "Разобрано по делу",
             "Договорились, %", "Перезвон назначен, %", "Отказ, %", "Не решено, %", "Упущено шансов, %", "Новых потребностей", "Заявок по звонкам",
             "Балл «следующий шаг»", "Балл «объекты»", "Балл «кто решает»"]
    for i, h in enumerate(heads, 1):
        ws.cell(4, i, h)
    style_head(ws, 4, len(heads))
    ws.row_dimensions[4].height = 48
    rng = lambda col: f"'По дням'!${col}$2:${col}${last}"
    for r, wk in enumerate(weeks, 5):
        crit = f"{rng('B')},$A{r}"
        ws.cell(r, 1, wk)
        ws.cell(r, 2, f"=COUNTIFS({crit})")
        ws.cell(r, 3, f"=SUMIFS({rng('C')},{crit})")
        ws.cell(r, 4, f"=SUMIFS({rng('D')},{crit})")
        ws.cell(r, 5, f"=IFERROR(D{r}/B{r},0)")
        ws.cell(r, 6, f"=IFERROR(SUMIFS({rng('E')},{crit})/B{r},0)")
        ws.cell(r, 7, f'=IF(SUMIFS({rng("P")},{crit})=0,"нет плана",SUMIFS({rng("Q")},{crit})/SUMIFS({rng("P")},{crit}))')
        ws.cell(r, 8, f"=SUMIFS({rng('F')},{crit})")
        for c, col in zip((9, 10, 11, 12, 13), ("G", "H", "I", "J", "K")):
            ws.cell(r, c, f"=IFERROR(SUMIFS({rng(col)},{crit})/H{r},0)")
        ws.cell(r, 14, f"=SUMIFS({rng('L')},{crit})")
        ws.cell(r, 15, f"=SUMIFS({rng('O')},{crit})")
        for c, col in zip((16, 17, 18), ("R", "S", "T")):
            ws.cell(r, c, f'=IFERROR(AVERAGEIFS({rng(col)},{crit}),"нет разбора")')
        for c in range(1, len(heads) + 1):
            ws.cell(r, c).font, ws.cell(r, c).border = Font(name=FONT), BOX
        for c in (5, 6):
            ws.cell(r, c).number_format = "0.0"
        for c in (7, 9, 10, 11, 12, 13):
            ws.cell(r, c).number_format = "0%"
        for c in (16, 17, 18):
            ws.cell(r, c).number_format = "0.00"
    tr = 5 + len(weeks)
    ws.cell(tr, 1, "Итого / в среднем")
    for c in (3, 4, 8, 14, 15):
        ws.cell(tr, c, f"=SUM({L(c)}5:{L(c)}{tr-1})")
    ws.cell(tr, 2, f"=SUM(B5:B{tr-1})")
    ws.cell(tr, 5, f"=IFERROR(D{tr}/B{tr},0)")
    for c in range(1, len(heads) + 1):
        ws.cell(tr, c).font, ws.cell(tr, c).border = Font(name=FONT, bold=True), BOX
    ws.cell(tr, 5).number_format = "0.0"
    ws.column_dimensions["A"].width = 18
    for i in range(2, len(heads) + 1):
        ws.column_dimensions[L(i)].width = 13
    ws.freeze_panes = "B5"

    # ── Лист «Бонус (пример)»
    wbn = wb.create_sheet("Бонус (пример)", 1)
    wbn["A1"] = f"{name}: расчёт бонуса по неделям (ПРИМЕР: ставки и маржа условные)"
    wbn["A1"].font = Font(name=FONT, bold=True, size=14)
    wbn["A3"], wbn["A4"] = "Параметры (жёлтые ячейки меняет владелец)", ""
    wbn["A3"].font = Font(name=FONT, bold=True)
    params = [("Средняя выручка одной заявки, ₽", 164000, "#,##0", "средняя сделка 2025 по выгрузке CRM от 19.11.2026 (1,71 млрд ₽ / 10 415 сделок)"),
              ("Маржа с заявки, %", 0.20, "0%", "УСЛОВНО: подставьте настоящую маржу"),
              ("Ставка бонуса, % от маржи", 0.04, "0.0%", "пример 3–5 %"),
              ("Допуск: разговоров от 20 с в день не меньше", 45, "0", "условие допуска, не источник денег"),
              ("Допуск: набрано из плана не меньше", 0.80, "0%", "план из CRM (список «План звонка»)"),
              ("Допуск: средний балл навыков не меньше", 1.0, "0.0", "«следующий шаг», «объекты», «кто решает» по шкале 0–2")]
    for i, (lab, val, fmt, note) in enumerate(params, 5):
        wbn.cell(i, 1, lab).font = Font(name=FONT)
        c = wbn.cell(i, 2, val)
        c.number_format, c.fill, c.border, c.font = fmt, INPUT, BOX, Font(name=FONT, color="0000FF")
        wbn.cell(i, 3, note).font = Font(name=FONT, italic=True, color="666666")
    h0 = 13
    bh = ["Неделя", "Заявок по звонкам", "Выручка по заявкам, ₽", "Маржа, ₽", "Разговоров в день", "Допуск: активность", "Набрано из плана", "Допуск: план",
          "Средний балл навыков", "Допуск: качество", "Бонус, ₽", "Если бы допуски не нужны, ₽", "Что мешает бонусу"]
    for i, h in enumerate(bh, 1):
        wbn.cell(h0, i, h)
    style_head(wbn, h0, len(bh))
    wbn.row_dimensions[h0].height = 48
    for k, wk in enumerate(weeks):
        r, sr = h0 + 1 + k, 5 + k
        wbn.cell(r, 1, f"='Сводка недели'!A{sr}")
        wbn.cell(r, 2, f"='Сводка недели'!O{sr}")
        wbn.cell(r, 3, f"=B{r}*$B$5")
        wbn.cell(r, 4, f"=C{r}*$B$6")
        wbn.cell(r, 5, f"='Сводка недели'!E{sr}")
        wbn.cell(r, 6, f'=IF(E{r}>=$B$8,"да","нет")')
        wbn.cell(r, 7, f"='Сводка недели'!G{sr}")
        wbn.cell(r, 8, f'=IF(ISNUMBER(G{r}),IF(G{r}>=$B$9,"да","нет"),"нет данных")')
        wbn.cell(r, 9, f"=IFERROR(AVERAGE('Сводка недели'!P{sr}:R{sr}),\"нет разбора\")")
        wbn.cell(r, 10, f'=IF(ISNUMBER(I{r}),IF(I{r}>=$B$10,"да","нет"),"нет данных")')
        wbn.cell(r, 11, f'=IF(AND(F{r}="да",OR(H{r}="да",H{r}="нет данных"),J{r}="да"),D{r}*$B$7,0)')
        wbn.cell(r, 12, f"=D{r}*$B$7")
        wbn.cell(r, 13, f'=IF(K{r}>0,"всё в норме",TRIM(IF(F{r}="нет","активность; ","")&IF(H{r}="нет","план; ","")&IF(J{r}<>"да","качество (навыки); ","")))')
        for c in range(1, len(bh) + 1):
            wbn.cell(r, c).font, wbn.cell(r, c).border = Font(name=FONT), BOX
        for c, f in ((3, "#,##0"), (4, "#,##0"), (11, "#,##0"), (12, "#,##0"), (5, "0.0"), (7, "0%"), (9, "0.00")):
            wbn.cell(r, c).number_format = f
    lr = h0 + len(weeks)
    wbn.cell(lr + 1, 1, "Итого").font = Font(name=FONT, bold=True)
    for c in (2, 3, 4, 11, 12):
        x = wbn.cell(lr + 1, c, f"=SUM({L(c)}{h0+1}:{L(c)}{lr})")
        x.font, x.border = Font(name=FONT, bold=True), BOX
        if c != 2:
            x.number_format = "#,##0"
    from openpyxl.formatting.rule import CellIsRule
    for col in ("F", "H", "J"):
        wbn.conditional_formatting.add(f"{col}{h0+1}:{col}{lr}", CellIsRule(operator="equal", formula=['"да"'], fill=GOOD))
        wbn.conditional_formatting.add(f"{col}{h0+1}:{col}{lr}", CellIsRule(operator="equal", formula=['"нет"'], fill=BAD))
    wbn.column_dimensions["A"].width = 46
    for i in range(2, len(bh) + 1):
        wbn.column_dimensions[L(i)].width = 16
    wbn.column_dimensions["M"].width = 40
    wbn.column_dimensions["C"].width = 22

    # ── Лист «Допущения»
    wa = wb.create_sheet("Допущения")
    notes = ["Откуда цифры и чего в них нет",
             "• Звонки (исходящие, разговоры от 20 с, минуты) — база звонков ВАТС в дашборде, по рабочим дням.",
             "• Исходы разговоров, упущенные шансы, новые потребности, баллы навыков — тренерский разбор Claude по расшифровке (таблица coach_calls). Балл: 2 — хорошо, 1 — слабо, 0 — не сделал.",
             "• Разбор есть не по всем звонкам: берутся разговоры от 20 с с готовой расшифровкой. 24.11 разбор не делался — в сводке по этому дню только звонки.",
             "• Заявки по звонкам — заявки CRM, которые наша система нашла у контактов звонков менеджера (call_orders). Это не все заявки отдела и не гарантия, что их привёл именно звонок.",
             "• План из CRM («План звонка») есть только на дни, когда мы его собирали: 20.11, 23.11, 25.11, 01.12, 02.12. На остальные дни ячейки пустые, это не нули.",
             "• Выручка и маржа в расчёте бонуса — УСЛОВНЫЕ: средний чек 2025 года и 20 % маржи для примера. Реальную выручку и маржу по заявкам из прозвона в CRM мы пока не собираем: нужна метка «источник = прозвон» и цена исполнителя.",
             "• Бонус платится только если выполнены три допуска: активность, исполнение плана, качество разговоров. Так нельзя «накрутить» короткие звонки.",
             "• Все проценты и пороги — предложения для обсуждения, не действующая схема оплаты."]
    for i, t in enumerate(notes, 1):
        wa.cell(i, 1, t).font = Font(name=FONT, bold=(i == 1), size=13 if i == 1 else 11)
        wa.cell(i, 1).alignment = Alignment(wrap_text=True, vertical="top")
    wa.column_dimensions["A"].width = 150
    wb.save(a.out)
    print("сохранено", a.out, "дней", len(days), "недель", len(weeks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
