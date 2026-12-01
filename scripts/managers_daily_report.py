#!/usr/bin/env python
"""Ежедневный отчёт владельцу по менеджерам: накопительный xlsx + сообщение в Telegram.

    /home/claude/dashboard/.venv/bin/python scripts/managers_daily_report.py            собрать файл, показать текст (не слать)
    ... --apply                                                                         ещё и отправить в Telegram (текст + файл)
    ... --date 2026-11-23                                                               считать «вчера» как эту дату

Файл пересобирается из базы целиком за период с START по «вчера» — повторный запуск даёт тот же результат, ничего не двоится.
Файл: data/reports/managers_daily.xlsx (на Mac его копирует dashboard-managers-daily-mac.service).
Дозвон = разговор дольше 0 с (статусу ВАТС не верим). Ткачевин — заявки и задачи, Никитин — техника в «Транспорт» и сделки.
Владелец (Сибиряков) в менеджеры не входит. Только чтение базы. Запускать под claude (токен бота — в .env).
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "data" / "reports" / "managers_daily.xlsx"
START = date(2026, 11, 16)
EXCLUDE = {"сибиряков"}
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
DEPT = {"продажи": "продажи", "прозвон": "тёплый прозвон", "поиск": "поиск техники", "ключевые_клиенты": "ключевые клиенты"}
TK, NK = "ткачевин", "никитин"

HEAD = PatternFill("solid", fgColor="2F4B6E")
SUB = PatternFill("solid", fgColor="DCE6F1")
TOT = PatternFill("solid", fgColor="F2F2F2")
THIN = Side(style="thin", color="BBBBBB")
BR = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)


def put(ws, r, row, head=False, bold=False, fill=None):
    for i, v in enumerate(row, 1):
        x = ws.cell(r, i, v)
        x.border = BR
        x.font = Font(name="Arial", size=10, bold=head or bold, color="FFFFFF" if head else "000000")
        if head:
            x.fill = HEAD
            x.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        else:
            x.alignment = Alignment(vertical="top", horizontal="left" if i <= 2 and isinstance(v, str) else "center", wrap_text=True)
            if fill:
                x.fill = fill


def title(ws, text, note=None):
    ws["A1"] = text
    ws["A1"].font = Font(name="Arial", size=13, bold=True)
    if note:
        ws["A2"] = note
        ws["A2"].font = Font(name="Arial", size=9, italic=True, color="555555")


def fmt(d: date) -> str:
    return f"{WD[d.weekday()]} {d:%d.%m}"


def build(yesterday: date):
    c = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=60)
    q = lambda s, *a: c.execute(s, a).fetchall()
    a, b = START.isoformat(), yesterday.isoformat()
    days = [START + timedelta(i) for i in range((yesterday - START).days + 1)]
    iso = [d.isoformat() for d in days]

    mgrs = [m for m in q("select vats_login,display_name,dept from managers where active=1 and is_demo=0") if m[0] not in EXCLUDE]
    info = {lg: (nm.strip(), DEPT.get(dp, dp)) for lg, nm, dp in mgrs}
    calls = {}   # (login, date, dir) -> (всего, дозвонов, сек, ≥20 с)
    for lg, d, dr, n, ans, sec, a20 in q(
            "select vats_login,local_date,direction,count(*),sum(duration_sec>0),sum(duration_sec),sum(duration_sec>=20) "
            "from calls where local_date between ? and ? and is_demo=0 group by 1,2,3", a, b):
        if lg in info:
            calls[(lg, d, dr)] = (n, ans or 0, sec or 0, a20 or 0)
    g = lambda lg, d, dr, i: calls.get((lg, d, dr), (0, 0, 0, 0))[i]
    order = sorted({k[0] for k in calls}, key=lambda l: -sum(g(l, d, "out", 0) for d in iso))

    def act(login, ent, cond, distinct=False):
        col = "count(distinct entity_id)" if distinct else "count(*)"
        return {d: n for d, n in q(f"select local_date,{col} from activities where vats_login=? and entity_type=? and {cond} and local_date between ? and ? group by 1", login, ent, a, b)}

    wb = Workbook()
    # ---------- Вчера
    ws = wb.active
    ws.title = "Вчера"
    yd = yesterday.isoformat()
    title(ws, f"Менеджеры за {fmt(yesterday)}.{yesterday.year}",
          "Попытки — все исходящие. Дозвон — разговор дольше 0 с. «≥20 с» — содержательный разговор. Минуты — длительность разговоров.")
    put(ws, 4, ["Менеджер", "Отдел", "Попытки", "Дозвоны", "% дозвона", "Разговор ≥20 с", "Минуты исходящих", "Входящие", "Входящие: приняты", "Минуты входящих", "Минуты всего"], head=True)
    ws.row_dimensions[4].height = 44
    r, S = 5, [0] * 8
    for l in order:
        o = [g(l, yd, "out", i) for i in range(4)]
        n = [g(l, yd, "in", i) for i in range(4)]
        if not (o[0] or n[0]):
            continue
        put(ws, r, [info[l][0], info[l][1], o[0], o[1], (o[1] / o[0]) if o[0] else None, o[3], round(o[2] / 60), n[0], n[1], round(n[2] / 60), round((o[2] + n[2]) / 60)])
        ws.cell(r, 5).number_format = "0%"
        for i, v in enumerate([o[0], o[1], o[3], o[2] / 60, n[0], n[1], n[2] / 60, (o[2] + n[2]) / 60]):
            S[i] += v
        r += 1
    put(ws, r, ["ИТОГО", "", round(S[0]), round(S[1]), (S[1] / S[0]) if S[0] else None, round(S[2]), round(S[3]), round(S[4]), round(S[5]), round(S[6]), round(S[7])], bold=True, fill=TOT)
    ws.cell(r, 5).number_format = "0%"
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 18
    for col in "CDEFGHIJK":
        ws.column_dimensions[col].width = 13
    day_tot = {"calls": S}

    # ---------- По неделям
    ws = wb.create_sheet("По неделям")
    title(ws, "Недели (пн–вс), накопительно", "Неделя считается с понедельника; текущая — по вчерашний день включительно.")
    weeks = {}
    for d in days:
        weeks.setdefault(d - timedelta(d.weekday()), []).append(d.isoformat())
    put(ws, 4, ["Менеджер", "Неделя", "Попытки", "Дозвоны", "% дозвона", "Разговор ≥20 с", "Минуты всего", "Входящие: приняты"], head=True)
    r = 5
    for w, ds in sorted(weeks.items(), reverse=True):
        label = f"{w:%d.%m}–{(w + timedelta(6)):%d.%m}" + (" (идёт)" if len(ds) < 7 else "")
        for l in order:
            o = [sum(g(l, d, "out", i) for d in ds) for i in range(4)]
            n = [sum(g(l, d, "in", i) for d in ds) for i in range(4)]
            if not (o[0] or n[0]):
                continue
            put(ws, r, [info[l][0], label, o[0], o[1], (o[1] / o[0]) if o[0] else None, o[3], round((o[2] + n[2]) / 60), n[1]])
            ws.cell(r, 5).number_format = "0%"
            r += 1
        r += 1
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 20
    for col in "CDEFGH":
        ws.column_dimensions[col].width = 13
    ws.freeze_panes = "A5"

    # ---------- По дням (все)
    ws = wb.create_sheet("По дням (все)")
    title(ws, "Каждый день по каждому менеджеру", "Новые дни добавляются сверху. Можно фильтровать по менеджеру.")
    put(ws, 4, ["Дата", "Менеджер", "Попытки", "Дозвоны", "% дозвона", "Разговор ≥20 с", "Минуты исходящих", "Входящие: приняты", "Минуты входящих", "Минуты всего"], head=True)
    r = 5
    for d in reversed(iso):
        for l in order:
            o = [g(l, d, "out", i) for i in range(4)]
            n = [g(l, d, "in", i) for i in range(4)]
            if not (o[0] or n[0]):
                continue
            put(ws, r, [f"{WD[date.fromisoformat(d).weekday()]} {d[8:]}.{d[5:7]}", info[l][0], o[0], o[1], (o[1] / o[0]) if o[0] else None, o[3], round(o[2] / 60), n[1], round(n[2] / 60), round((o[2] + n[2]) / 60)])
            ws.cell(r, 5).number_format = "0%"
            r += 1
    ws.auto_filter.ref = f"A4:J{r - 1}"
    ws.column_dimensions["A"].width = 12
    ws.column_dimensions["B"].width = 30
    for col in "CDEFGHIJ":
        ws.column_dimensions[col].width = 13
    ws.freeze_panes = "A5"

    # ---------- Ткачевин
    tk_orders = act(TK, "Order", "action='create'")
    tk_tasks = act(TK, "Diary", "action='create'")
    tk_check = act(TK, "Diary", "action='create' and entity_title='ЧЕК'")
    tk_closed = act(TK, "Diary", "action='update' and summary like 'Выполнено: —%'")
    ws = wb.create_sheet("Ткачевин")
    title(ws, "Ткачевин — тёплый прозвон: звонки, заявки, задачи", "Заявки и задачи — созданные им в Synergy; «закрыто» — отметки «Выполнено». Новые дни сверху, итог по периоду — внизу.")
    put(ws, 4, ["Дата", "Попытки", "Дозвоны", "% дозвона", "Разговор ≥20 с", "Минуты исходящих", "Создано заявок", "Поставлено задач", "из них «ЧЕК»", "Закрыто задач"], head=True)
    r, tot = 5, [0] * 9
    for d in reversed(iso):
        v = [g(TK, d, "out", 0), g(TK, d, "out", 1), g(TK, d, "out", 3), round(g(TK, d, "out", 2) / 60), tk_orders.get(d, 0), tk_tasks.get(d, 0), tk_check.get(d, 0), tk_closed.get(d, 0)]
        wk = date.fromisoformat(d).weekday() >= 5
        put(ws, r, [fmt(date.fromisoformat(d)), v[0], v[1], (v[1] / v[0]) if v[0] else None] + v[2:], fill=TOT if wk else None)
        ws.cell(r, 4).number_format = "0%"
        r += 1
        tot = [x + y for x, y in zip(tot, [v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], 0])]
    put(ws, r, ["ИТОГО", tot[0], tot[1], (tot[1] / tot[0]) if tot[0] else None, tot[2], tot[3], tot[4], tot[5], tot[6], tot[7]], bold=True, fill=SUB)
    ws.cell(r, 4).number_format = "0%"
    ws.column_dimensions["A"].width = 14
    for col in "BCDEFGHIJ":
        ws.column_dimensions[col].width = 13
    ws.freeze_panes = "A5"
    tk_y = (g(TK, yd, "out", 0), g(TK, yd, "out", 1), round(g(TK, yd, "out", 2) / 60), tk_orders.get(yd, 0), tk_tasks.get(yd, 0), tk_closed.get(yd, 0))

    # ---------- Никитин
    nk_new = act(NK, "Transport", "action='create'")
    nk_upd = act(NK, "Transport", "action='update'", distinct=True)
    nk_deals = act(NK, "Deal", "1=1", distinct=True)
    nk_dact = act(NK, "Deal", "1=1")
    nk_cont = act(NK, "Contact", "action='create'")
    ws = wb.create_sheet("Никитин")
    title(ws, "Никитин — поиск техники: звонки, техника в «Транспорт», сделки", "«Новых карточек» — созданные карточки техники; «Сделок» — разных сделок, где он что-то менял. Новые дни сверху.")
    put(ws, 4, ["Дата", "Попытки", "Дозвоны", "% дозвона", "Разговор ≥20 с", "Минуты исходящих", "Новых карточек техники", "Обновлено карточек", "Сделок затронуто", "Действий в сделках", "Создано контактов"], head=True)
    r, tot = 5, [0] * 10
    for d in reversed(iso):
        v = [g(NK, d, "out", 0), g(NK, d, "out", 1), g(NK, d, "out", 3), round(g(NK, d, "out", 2) / 60), nk_new.get(d, 0), nk_upd.get(d, 0), nk_deals.get(d, 0), nk_dact.get(d, 0), nk_cont.get(d, 0)]
        wk = date.fromisoformat(d).weekday() >= 5
        put(ws, r, [fmt(date.fromisoformat(d)), v[0], v[1], (v[1] / v[0]) if v[0] else None] + v[2:], fill=TOT if wk else None)
        ws.cell(r, 4).number_format = "0%"
        r += 1
        tot = [x + y for x, y in zip(tot, v + [0])]
    uniq_deals = len(q("select distinct entity_id from activities where vats_login=? and entity_type='Deal' and local_date between ? and ?", NK, a, b))
    put(ws, r, ["ИТОГО", tot[0], tot[1], (tot[1] / tot[0]) if tot[0] else None, tot[2], tot[3], tot[4], tot[5], uniq_deals, tot[7], tot[8]], bold=True, fill=SUB)
    ws.cell(r, 4).number_format = "0%"
    ws.cell(r + 1, 1, "«Сделок затронуто» в итоге — число разных сделок за весь период.").font = Font(name="Arial", size=9, italic=True)
    ws.column_dimensions["A"].width = 14
    for col in "BCDEFGHIJK":
        ws.column_dimensions[col].width = 13
    ws.freeze_panes = "A5"
    nk_y = (g(NK, yd, "out", 0), g(NK, yd, "out", 1), round(g(NK, yd, "out", 2) / 60), nk_new.get(yd, 0), nk_deals.get(yd, 0))

    # ---------- Поиск техники (разбор звонков исполнителям: отдел продаж + отдел поиска)
    import json
    from app.search_calls import bogus_transcript
    sc = [x[:-2] for x in q("select s.local_date,s.vats_login,s.asked_type,s.offered,s.presented,s.clarified,s.prices_json,s.busy_json,s.haggle_json,s.verdict,t.text,k.duration_sec "
           "from search_checks s left join transcripts t on t.call_uid=s.call_uid left join calls k on k.uid=s.call_uid "
           "where s.is_demo=0 and s.local_date between ? and ? and (s.asked_type!='' or s.offered not in ('','[]'))", a, b)
          if not bogus_transcript(x[-2], x[-1])]
    sdept = {lg: dp for lg, dp in q("select vats_login,dept from managers")}
    stat: dict[tuple[str, str], dict] = {}
    types: dict[str, dict[str, int]] = {}
    for d, lg, asked, offered, pres, clar, pj, bj, hj, verdict in sc:
        if sdept.get(lg) not in ("продажи", "поиск"):
            continue
        s = stat.setdefault((d, lg), {"n": 0, "pres": 0, "more": 0, "price": 0, "hag": 0, "busy": 0, "asked_date": 0, "nobase": 0})
        s["n"] += 1
        s["pres"] += bool(pres)
        s["more"] += bool(clar)
        pr, bs = json.loads(pj or "[]"), json.loads(bj or "[]")
        s["price"] += bool(pr)
        s["hag"] += bool(pr) and bool(json.loads(hj or "{}"))
        s["busy"] += any(x.get("state") == "занята" for x in bs)
        s["asked_date"] += any(x.get("state") == "занята" and x.get("manager_asked") for x in bs)
        s["nobase"] += verdict in ("missing", "no_cards")
        if asked:
            types.setdefault(asked, {}).setdefault(lg, 0)
            types[asked][lg] += 1
    ws = wb.create_sheet("Поиск техники")
    title(ws, "Поиск техники: звонки исполнителям и оценка менеджеров",
          "Разбираются исходящие, где менеджер спрашивал технику у исполнителя. Презентация, «что ещё есть», торг и вопрос о дате освобождения "
          "засчитываются только с цитатой из разговора. Торг — только там, где исполнитель назвал цену; дата — только там, где техника занята.")
    put(ws, 4, ["Дата", "Менеджер", "Звонков по поиску", "Представил компанию", "Спросил, что ещё есть", "Исполнитель назвал цену", "Из них торговался",
                "Техника занята", "Из них спросил дату", "Нет в базе CRM (тип/исполнитель)"], head=True)
    ws.row_dimensions[4].height = 58
    r = 5
    for (d, lg), s in sorted(stat.items(), key=lambda kv: (kv[0][0], kv[0][1]), reverse=True):
        put(ws, r, [f"{WD[date.fromisoformat(d).weekday()]} {d[8:]}.{d[5:7]}", info.get(lg, (lg,))[0], s["n"], s["pres"], s["more"], s["price"],
                    s["hag"], s["busy"], s["asked_date"], s["nobase"]])
        r += 1
    r += 2
    ws.cell(r, 1, "Какую технику ищут (тип, о котором спрашивал менеджер) — за весь период").font = Font(name="Arial", size=10, bold=True)
    r += 1
    mg = sorted({lg for t in types.values() for lg in t})
    put(ws, r, ["Тип техники", ""] + [info.get(lg, (lg,))[0].split()[0] for lg in mg] + ["Всего"], head=True)
    r += 1
    for t, per in sorted(types.items(), key=lambda kv: -sum(kv[1].values())):
        put(ws, r, [t, ""] + [per.get(lg, 0) for lg in mg] + [sum(per.values())])
        r += 1
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 26
    for col in "CDEFGHIJKLMNOP":
        ws.column_dimensions[col].width = 13
    ws.freeze_panes = "A5"
    sy = [0] * 7
    for (d, lg), s in stat.items():
        if d == yd:
            for i, k in enumerate(("n", "pres", "more", "price", "hag", "busy", "asked_date")):
                sy[i] += s[k]
    search_line = (f"Поиск техники (вчера): звонков {sy[0]}; представили компанию {sy[1]}, спросили «что ещё есть» {sy[2]}; "
                   f"цену назвали в {sy[3]}, торговались в {sy[4]}; техника занята в {sy[5]}, дату спросили в {sy[6]}.") if sy[0] else "Поиск техники (вчера): разобранных звонков нет."

    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)

    pct = lambda x, y: f"{x / y * 100:.0f}%" if y else "—"
    lines = [f"Менеджеры за {fmt(yesterday)}.{yesterday.year}",
             f"Все: попыток {round(S[0])}, дозвонов {round(S[1])} ({pct(S[1], S[0])}), минут разговоров {round(S[7])}.", ""]
    top = []
    for l in order:
        o = [g(l, yd, "out", i) for i in range(2)]
        mins = round((g(l, yd, "out", 2) + g(l, yd, "in", 2)) / 60)
        if o[0] or g(l, yd, "in", 0):
            top.append(f"• {info[l][0].split()[0]}: {o[0]} поп. / {o[1]} дозв. / {mins} мин (вх.+исх.)")
    lines += top + [""]
    lines.append(f"Ткачевин: {tk_y[0]} поп., {tk_y[1]} дозв., {tk_y[2]} мин исх.; заявок создано {tk_y[3]}, задач поставлено {tk_y[4]}, закрыто {tk_y[5]}.")
    lines.append(f"Никитин: {nk_y[0]} поп., {nk_y[1]} дозв., {nk_y[2]} мин исх.; техники добавлено в «Транспорт» {nk_y[3]}, сделок затронуто {nk_y[4]}.")
    lines.append(search_line)
    if yesterday.weekday() >= 5:
        lines.append("(выходной — данные могут быть неполными)")
    lines.append("Файл с историей по дням приложен.")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="какой день считать «вчера» (по умолчанию — вчерашний)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    yesterday = date.fromisoformat(a.date) if a.date else date.today() - timedelta(days=1)
    text = build(yesterday)
    print(text)
    print("файл:", OUT)
    if not a.apply:
        return 0
    from app.config import get_settings
    s = get_settings()
    api = f"https://api.telegram.org/bot{s.watchdog_bot_token}"
    httpx.post(f"{api}/sendMessage", data={"chat_id": s.watchdog_chat_id, "text": text[:3900]}, timeout=30).raise_for_status()
    with OUT.open("rb") as f:
        httpx.post(f"{api}/sendDocument", data={"chat_id": s.watchdog_chat_id},
                   files={"document": (f"Отчёт по менеджерам {yesterday:%d.%m.%Y}.xlsx", f)}, timeout=60).raise_for_status()
    miss = OUT.parent / "suppliers_not_in_crm.xlsx"
    if miss.exists():
        with miss.open("rb") as f:
            httpx.post(f"{api}/sendDocument", data={"chat_id": s.watchdog_chat_id, "caption": "Исполнители и техника, которых нет в базе «Транспорт» CRM"},
                       files={"document": (f"Исполнители не в CRM {yesterday:%d.%m.%Y}.xlsx", f)}, timeout=60).raise_for_status()
    print("отправлено в Telegram")
    return 0


sys.exit(main())
