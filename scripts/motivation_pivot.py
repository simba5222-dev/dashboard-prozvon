#!/usr/bin/env python
"""Сводная таблица мотивации менеджера прозвона по неделям (Ткачевин).

    sudo -u claude .venv/bin/python scripts/motivation_pivot.py --login ткачевин --since 2026-11-16 --out data/motivation_pivot_tkachevin.xlsx [--no-fetch]

Показатели: 1) звонки; 2) заявки созданные и доведённые до сделки; 3) задачи; 4) наполнение карточки (потребность, объекты, ИНН);
5) 3 % от дельты совершённых сделок (дельта = Сумма З − Сумма И); главный — доля «оживлённых» клиентов (в пуле «не работали 3+ мес»,
до кого дозвонился ≥20 с, и после звонка у компании появилась сделка за 60 дней, считая только сделки, созданные после звонка).
Сделки читаются из CRM только на чтение (кэш data/motivation/deals_new.json).
"""
from __future__ import annotations

import argparse, json, re, sqlite3, sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
CACHE = ROOT / "data" / "motivation" / "deals_new.json"
DONE_NAMES = {"Работа завершена", "Период закрыт", "Выполнена"}
WINDOW = 60


def d10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def num(v):
    try:
        return float(str(v).replace(" ", "").replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


def wk(d: date) -> str:
    m = d - timedelta(days=d.weekday())
    return f"{m:%d.%m}–{m + timedelta(days=4):%d.%m}"


def fetch_deals(since: str) -> list[dict]:
    from app import collector as co
    from app.config import get_settings
    s = get_settings()
    cl = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=60.0)
    out = []
    for page in range(1, 80):
        q = cl.get("deals", per_page=50, page=page, sort="-created-at", include="stage,company,contact")
        inc = {(i["type"], str(i["id"])): i.get("attributes") or {} for i in q.get("included") or []}
        rows = q.get("data") or []
        stop = False
        for d in rows:
            a = d.get("attributes") or {}
            if str(a.get("created-at") or "")[:10] < since:
                stop = True
                continue
            rel = d.get("relationships") or {}
            st = (rel.get("stage") or {}).get("data")
            co_ = (rel.get("company") or {}).get("data")
            ct_ = (rel.get("contact") or {}).get("data")
            stg = inc.get(("deal-stages", str(st["id"])), {}) if st else {}
            cu = a.get("customs") or {}
            hi, ri = num(cu.get("custom-11384")), num(cu.get("custom-99"))
            out.append({"id": str(d["id"]), "number": a.get("number"), "created": str(a.get("created-at") or "")[:10],
                        "company_id": str(co_["id"]) if co_ else "", "contact_id": str(ct_["id"]) if ct_ else "", "stage": str(stg.get("name") or ""), "kind": str(stg.get("kind") or ""),
                        "sum_z": num(cu.get("custom-11983")) or num(a.get("amount")), "sum_i": num(cu.get("custom-11911")) or ((hi * ri) if hi and ri else None)})
        if stop or len(rows) < 50:
            break
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", default="ткачевин")
    ap.add_argument("--since", default="2026-11-16")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-fetch", action="store_true")
    a = ap.parse_args()
    deals = json.loads(CACHE.read_text(encoding="utf-8")) if a.no_fetch and CACHE.exists() else fetch_deals(a.since)
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    m = conn.execute("SELECT display_name, synergy_user FROM managers WHERE vats_login=?", (a.login,)).fetchone()
    name = m["display_name"]
    fio = name.split()[0]

    # пул «не работали 3+ мес»: телефон → компания
    pool = json.loads((ROOT / "data/call_plan/pool.json").read_text(encoding="utf-8"))["pool"]
    ph2co = {d10(r["phone"]): str(r["company_id"]) for r in pool if r.get("phone")}
    co_name = {str(r["company_id"]): r["company"] for r in pool}
    # пул пересобирался и уже не содержит тех, кому звонили, поэтому добираем из планов дней и списков
    for f in list((ROOT / "data/call_plan").glob("day_plan_*.json")) + list((ROOT / "data/call_plan").glob("top*.json")):
        try:
            rows = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for r in rows if isinstance(rows, list) else []:
            if r.get("phone") and r.get("company_id"):
                ph2co.setdefault(d10(r["phone"]), str(r["company_id"]))
                co_name.setdefault(str(r["company_id"]), r.get("company") or str(r["company_id"]))

    W: dict = defaultdict(lambda: defaultdict(float))
    # 1) звонки
    first_talk: dict[str, str] = {}
    unmapped = 0
    for r in conn.execute("SELECT local_date d, client_phone p, duration_sec s, direction dr FROM calls WHERE vats_login=? AND local_date>=? ORDER BY started_at", (a.login, a.since)):
        w = wk(date.fromisoformat(r["d"]))
        if r["dr"] != "out":
            continue
        W[w]["out"] += 1
        if (r["s"] or 0) >= 20:
            W[w]["talk"] += 1
            W[w]["min"] += (r["s"] or 0) / 60
            c = ph2co.get(d10(r["p"]))
            if c:
                first_talk.setdefault(c, r["d"])
            else:
                unmapped += 1
    # 2) заявки: созданные им и дошедшие до сделки (call_orders, ответственный — менеджер)
    for r in conn.execute("SELECT created_at, stage_kind FROM call_orders WHERE responsible LIKE ? AND substr(created_at,1,10)>=? AND is_demo=0", (fio + "%", a.since)):
        w = wk(date.fromisoformat(r["created_at"][:10]))
        W[w]["orders"] += 1
        W[w]["orders_won"] += r["stage_kind"] == "won"
    # 3) задачи
    for r in conn.execute("SELECT created_at, completed_at, status, due_date FROM call_tasks WHERE responsible LIKE ? AND is_demo=0", (fio + "%",)):
        if (r["created_at"] or "")[:10] >= a.since:
            W[wk(date.fromisoformat(r["created_at"][:10]))]["tasks"] += 1
        if (r["completed_at"] or "")[:10] >= a.since:
            W[wk(date.fromisoformat(r["completed_at"][:10]))]["tasks_done"] += 1
    overdue = conn.execute("SELECT COUNT(*) FROM call_tasks WHERE responsible LIKE ? AND status='overdue' AND is_demo=0", (fio + "%",)).fetchone()[0]
    # 4) наполнение карточек (по разобранным звонкам)
    for r in conn.execute("""SELECT c.local_date d, k.contact_found cf, k.need_filled nf, k.objects_filled ob, k.inn_filled inn FROM card_checks k JOIN calls c ON c.uid=k.call_uid
        WHERE c.vats_login=? AND c.local_date>=? AND k.is_demo=0""", (a.login, a.since)):
        w = wk(date.fromisoformat(r["d"]))
        W[w]["cards"] += 1
        W[w]["need"] += bool(r["nf"]); W[w]["obj"] += bool(r["ob"]); W[w]["inn"] += bool(r["inn"])
    # 5) и главный: сделки по клиентам, до которых он дозвонился (сделка создана после первого разговора, ≤60 дней)
    ct2co = {}
    for r in pool:
        if r.get("contact_id"):
            ct2co[str(r["contact_id"])] = str(r["company_id"])
    for f in list((ROOT / "data/call_plan").glob("day_plan_*.json")) + list((ROOT / "data/call_plan").glob("top*.json")):
        try:
            rows = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for r in rows if isinstance(rows, list) else []:
            if r.get("contact_id") and r.get("company_id"):
                ct2co.setdefault(str(r["contact_id"]), str(r["company_id"]))
    by_co = defaultdict(list)
    for d in deals:      # у большинства новых сделок компании нет, только контакт: берём компанию контакта из наших списков
        by_co[d["company_id"] or ct2co.get(d.get("contact_id", ""), "")].append(d)
    rows_rev, delta_rows = [], []
    for c, day in sorted(first_talk.items(), key=lambda x: x[1]):
        t0 = date.fromisoformat(day)
        ds = [d for d in by_co.get(c, []) if t0 <= date.fromisoformat(d["created"]) <= t0 + timedelta(days=WINDOW)]
        done = [d for d in ds if d["kind"] == "won" or d["stage"] in DONE_NAMES]
        rows_rev.append((wk(t0), co_name.get(c, c), day, len(ds), len(done), sum(d["sum_z"] or 0 for d in done)))
        W[wk(t0)]["reached"] += 1
        W[wk(t0)]["revived"] += bool(ds)
        W[wk(t0)]["revived_done"] += bool(done)
        for d in done:
            dl = (d["sum_z"] or 0) - (d["sum_i"] or 0) if d["sum_i"] is not None and d["sum_z"] else None
            delta_rows.append((wk(t0), co_name.get(c, c), d["number"], d["stage"], d["sum_z"], d["sum_i"], dl))
            if dl is not None:
                W[wk(t0)]["delta"] += dl
            else:
                W[wk(t0)]["no_sum_i"] += 1

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as L
    F = "Arial"; thin = Side(style="thin", color="BBBBBB"); BOX = Border(left=thin, right=thin, top=thin, bottom=thin)
    HEAD = PatternFill("solid", fgColor="1F3A4D"); INP = PatternFill("solid", fgColor="FFF2CC"); KEY = PatternFill("solid", fgColor="E2F0D9")
    wb = Workbook(); ws = wb.active; ws.title = "Сводка по неделям"
    ws["A1"] = f"{name}: сводная таблица мотивации"; ws["A1"].font = Font(name=F, bold=True, size=14)
    ws["A2"] = "Ставка с дельты"; ws["B2"] = 0.03; ws["B2"].number_format = "0.0%"; ws["B2"].fill = INP; ws["B2"].font = Font(name=F, color="0000FF")
    ws["C2"] = f"Дельта = Сумма З − Сумма И. Окно «оживления» — {WINDOW} дней после первого разговора."; ws["C2"].font = Font(name=F, italic=True, color="666666")
    groups = [("1. ЗВОНКИ", ["Исходящих", "Разговоров от 20 с", "Минут разговоров"]),
              ("2. ЗАЯВКИ", ["Создано", "Доведено до сделки"]),
              ("3. ЗАДАЧИ", ["Поставлено", "Выполнено"]),
              ("4. КАРТОЧКИ (по разобранным звонкам)", ["Проверено", "Потребность, %", "Объекты, %", "ИНН, %"]),
              ("5. ДЕЛЬТА", ["Дельта совершённых сделок, ₽", f"Бонус, ₽", "Сделок без Суммы И"]),
              ("ГЛАВНОЕ: ОЖИВЛЕНИЕ КЛИЕНТОВ", ["Дозвонился до клиентов из пула", "Появилась сделка", "Из них совершена", "% оживления (сделка)", "% оживления (совершена)"])]
    c = 1; ws.cell(4, 1, "Неделя"); c = 2
    for g, cols in groups:
        ws.cell(3, c, g).font = Font(name=F, bold=True)
        for h in cols:
            ws.cell(4, c, h); c += 1
    ncol = c - 1
    for i in range(1, ncol + 1):
        x = ws.cell(4, i); x.font = Font(name=F, bold=True, color="FFFFFF"); x.fill = HEAD; x.border = BOX; x.alignment = Alignment(wrap_text=True, horizontal="center", vertical="center")
    ws.row_dimensions[4].height = 60
    weeks = sorted(W, key=lambda s: datetime.strptime(s[:5] + ".2026", "%d.%m.%Y"))
    for r, w in enumerate(weeks, 5):
        v = W[w]; pc = lambda k: (v[k] / v["cards"]) if v["cards"] else None
        vals = [w, v["out"], v["talk"], round(v["min"]), v["orders"], v["orders_won"], v["tasks"], v["tasks_done"], v["cards"], pc("need"), pc("obj"), pc("inn"),
                round(v["delta"]), f"=M{r}*$B$2", v["no_sum_i"], v["reached"], v["revived"], v["revived_done"],
                f"=IF(P{r}=0,0,Q{r}/P{r})", f"=IF(P{r}=0,0,R{r}/P{r})"]
        for i, val in enumerate(vals, 1):
            x = ws.cell(r, i, val); x.font = Font(name=F); x.border = BOX
        for i in (10, 11, 12, 19, 20): ws.cell(r, i).number_format = "0%"
        for i in (13, 14): ws.cell(r, i).number_format = "#,##0"
        for i in (19, 20): ws.cell(r, i).fill = KEY
    tr = 5 + len(weeks); ws.cell(tr, 1, "Итого")
    for i in (2, 3, 4, 5, 6, 7, 8, 9, 13, 14, 15, 16, 17, 18):
        ws.cell(tr, i, f"=SUM({L(i)}5:{L(i)}{tr-1})")
    ws.cell(tr, 19, f"=IF(P{tr}=0,0,Q{tr}/P{tr})"); ws.cell(tr, 20, f"=IF(P{tr}=0,0,R{tr}/P{tr})")
    for i in range(1, ncol + 1):
        x = ws.cell(tr, i); x.font = Font(name=F, bold=True); x.border = BOX
    for i in (13, 14): ws.cell(tr, i).number_format = "#,##0"
    for i in (19, 20): ws.cell(tr, i).number_format = "0%"; ws.cell(tr, i).fill = KEY
    ws.cell(tr + 2, 1, f"Просрочено задач сейчас (всего): {overdue}").font = Font(name=F)
    ws.column_dimensions["A"].width = 16
    for i in range(2, ncol + 1): ws.column_dimensions[L(i)].width = 13
    ws.freeze_panes = "B5"

    def sheet(title, head, rows, widths):
        s = wb.create_sheet(title)
        for i, h in enumerate(head, 1):
            x = s.cell(1, i, h); x.font = Font(name=F, bold=True, color="FFFFFF"); x.fill = HEAD; x.border = BOX; x.alignment = Alignment(wrap_text=True)
        for r, row in enumerate(rows, 2):
            for i, val in enumerate(row, 1):
                x = s.cell(r, i, val); x.font = Font(name=F); x.border = BOX
        for i, wd in enumerate(widths, 1): s.column_dimensions[L(i)].width = wd
        s.freeze_panes = "A2"
    sheet("Оживлённые клиенты", ["Неделя", "Компания", "Первый разговор", f"Сделок за {WINDOW} дн.", "Из них совершено", "Сумма З совершённых, ₽"], rows_rev, [14, 40, 16, 14, 14, 20])
    sheet("Дельта по сделкам", ["Неделя", "Компания", "№ сделки", "Этап", "Сумма З, ₽", "Сумма И, ₽", "Дельта, ₽"], delta_rows, [14, 40, 12, 20, 14, 14, 14])
    s = wb.create_sheet("Допущения")
    notes = ["Как это считается и чего нет",
             f"• Клиент «оживлён»: компания из пула «работали, не звонили 3+ мес» (сборка 19.11.2026), с её контактом был разговор от 20 с, и в течение {WINDOW} дней после первого такого разговора в CRM создана сделка. Сделки, созданные до звонка, не считаются.",
             f"• Разговоры, где номер не найден в пуле (звонки «мимо плана» и входящие), в оживлении не участвуют: таких разговоров {unmapped}. Это занижает показатель.",
             "• Сделки читаются из CRM по дате создания с начала периода; дата сверки — на момент построения таблицы. Свежие сделки могут быть ещё не завершены.",
             "• Дельта = «Сумма З» − «Сумма И». Если у сделки нет «Суммы И», дельта не считается, сделка попадает в столбец «Сделок без Суммы И» — это занижает бонус.",
             "• Совершённая сделка: этап «Работа завершена», «Период закрыт», «Выполнена» или kind = won.",
             "• Заявки: заявки CRM, ответственный — менеджер (call_orders). Доведено до сделки — этап типа «Сделка».",
             "• Задачи: поставлены менеджером и закрыты по данным CRM (call_tasks).",
             "• Карточки: по разобранным нашей системой звонкам — заполнено ли поле потребности, объектов и ИНН. Это наполнение карточки контакта; отдельной проверки карточки компании в базе пока нет.",
             "• Ставка 3 % — жёлтая ячейка, меняется владельцем."]
    for i, t in enumerate(notes, 1):
        s.cell(i, 1, t).font = Font(name=F, bold=(i == 1)); s.cell(i, 1).alignment = Alignment(wrap_text=True, vertical="top")
    s.column_dimensions["A"].width = 150
    wb.save(a.out)
    print("сохранено", a.out, "сделок в кэше", len(deals), "дозвонился до клиентов пула", len(first_talk), "не опознано", unmapped)
    for w in weeks:
        v = W[w]; print(w, {k: round(x, 2) for k, x in v.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
