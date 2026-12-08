#!/usr/bin/env python
"""Отчёт по заявкам Synergy за 3 года: источники, техника, воронка, причины проигрыша, менеджеры. Вход — data/motivation/orders_3y.jsonl.
    .venv/bin/python scripts/orders_report.py --xlsx data/orders_report_3y.xlsx
«Дошла до сделки» = этап с kind=won («Сделка»); «провал» = kind=lost. «Настоящая заявка» = указан тип техники (иначе это служебная карточка с одним телефоном).
Три «года» — скользящие, до 7 декабря: Г1 07.12.2023–06.12.2024, Г2 → 06.12.2025, Г3 → 07.12.2026.
"""
import argparse, json
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "data/motivation"
CUTS = [("Г1: 12.2023–12.2024", "2023-12-07", "2024-12-07"), ("Г2: 12.2024–12.2025", "2024-12-07", "2025-12-07"), ("Г3: 12.2025–12.2026", "2025-12-07", "2026-12-08")]


def load():
    N = json.load(open(P / "orders_3y_names.json"))
    rows = [json.loads(l) for l in open(P / "orders_3y.jsonl")]
    seen, out = set(), []
    for r in rows:
        if r["id"] in seen or not ("2023-12-07" <= r["c"] < "2026-12-08"):
            continue
        seen.add(r["id"]); out.append(r)
    for r in out:
        st = N["stage"].get(r["st"] or "", ["", ""])
        r["stage"], r["kind"] = (st[0] or ""), (st[1] or "")
        r["period"] = next((c[0] for c in CUTS if c[1] <= r["c"] < c[2]), "")
        r["real"] = bool(r["tt"])
    return out, N


def pc(a, b):
    return a / b if b else 0.0


def group(rows, key, N=None, kind_names=None):
    g = defaultdict(lambda: Counter())
    for r in rows:
        k = key(r)
        g[k]["all"] += 1; g[k]["real"] += r["real"]
        g[k][r["kind"] or "other"] += 1
    return g


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--xlsx"); a = ap.parse_args()
    R, N = load()
    print("заявок за 3 года:", len(R), "настоящих (с типом техники):", sum(r["real"] for r in R))
    for p, _, _ in CUTS:
        rr = [r for r in R if r["period"] == p]; real = [r for r in rr if r["real"]]
        w = sum(r["kind"] == "won" for r in real); l = sum(r["kind"] == "lost" for r in real)
        print(p, "всего", len(rr), "настоящих", len(real), "сделок", w, "провалов", l, "в работе", len(real) - w - l, "конверсия от настоящих %.1f%%, от закрытых %.1f%%" % (100 * pc(w, len(real)), 100 * pc(w, w + l)))
    nm = lambda k, i: (N[k].get(i or "", "") if i else "")
    # источники
    print("\nИСТОЧНИКИ (настоящие заявки, 3 года):")
    G = group([r for r in R if r["real"]], lambda r: nm("source", r["src"]) or "не указан")
    for k, c in sorted(G.items(), key=lambda kv: -kv[1]["all"])[:14]:
        print(f"  {k[:34]:34} {c['all']:6} сделок {c['won']:5} провал {c['lost']:5} конв.от закрытых {100*pc(c['won'], c['won']+c['lost']):.0f}%")
    print("\nТЕХНИКА (топ-15):")
    G = group([r for r in R if r["real"]], lambda r: nm("tt", r["tt"]))
    for k, c in sorted(G.items(), key=lambda kv: -kv[1]["all"])[:15]:
        print(f"  {k[:34]:34} {c['all']:6} сделок {c['won']:5} конв.от закрытых {100*pc(c['won'], c['won']+c['lost']):.0f}%")
    print("\nПРИЧИНЫ ПРОВАЛА (настоящие заявки, 3 года):")
    L = Counter(nm("loss", r["lr"]) or "не указана" for r in R if r["real"] and r["kind"] == "lost")
    tl = sum(L.values())
    for k, v in L.most_common(14): print(f"  {k[:44]:44} {v:5} {100*v/tl:.0f}%")
    print("\nМЕНЕДЖЕРЫ (по числу сделок, 3 года):")
    G = group([r for r in R if r["real"]], lambda r: nm("user", r["rs"]) or "не назначен")
    for k, c in sorted(G.items(), key=lambda kv: -kv[1]["won"])[:15]:
        print(f"  {k[:30]:30} заявок {c['all']:5} сделок {c['won']:5} провал {c['lost']:5} конв.от закрытых {100*pc(c['won'], c['won']+c['lost']):.0f}%")
    if a.xlsx:
        xlsx(R, N, a.xlsx)


def xlsx(R, N, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook(); F = "Arial"; hd = PatternFill("solid", fgColor="D9E1F2"); fn = Font(name=F); fb = Font(name=F, bold=True)
    nm = lambda k, i: (N[k].get(i or "", "") if i else "")
    def sheet(title, headers, rows, widths, note=None):
        ws = wb.create_sheet(title); r0 = 1
        if note: ws.cell(1, 1, note).font = fb; r0 = 3
        for j, h in enumerate(headers, 1):
            c = ws.cell(r0, j, h); c.font = fb; c.fill = hd; c.alignment = Alignment(wrap_text=True, vertical="top")
        for i, row in enumerate(rows, r0 + 1):
            for j, v in enumerate(row, 1):
                c = ws.cell(i, j, v); c.font = fn
                if isinstance(v, float) and v <= 1.5 and j > 1: c.number_format = "0%"
                elif isinstance(v, (int, float)): c.number_format = "#,##0"
        for j, w in enumerate(widths, 1): ws.column_dimensions[chr(64 + j)].width = w
        ws.freeze_panes = ws.cell(r0 + 1, 2)
    wb.remove(wb.active)
    # 1 воронка по годам
    rows = []
    for p, _, _ in CUTS:
        rr = [r for r in R if r["period"] == p]; real = [r for r in rr if r["real"]]
        w = sum(r["kind"] == "won" for r in real); l = sum(r["kind"] == "lost" for r in real)
        rows.append([p, len(rr), len(real), w, l, len(real) - w - l, pc(w, len(real)), pc(w, w + l)])
    rows.append(["Итого", len(R), sum(r["real"] for r in R), sum(r["real"] and r["kind"] == "won" for r in R), sum(r["real"] and r["kind"] == "lost" for r in R), 0, 0.0, 0.0])
    t = rows[-1]; t[5] = t[2] - t[3] - t[4]; t[6] = pc(t[3], t[2]); t[7] = pc(t[3], t[3] + t[4])
    sheet("Воронка по годам", ["Период", "Всего карточек", "Настоящих заявок (с типом техники)", "Дошло до сделки", "Провал", "В работе", "Конверсия от настоящих", "Конверсия от закрытых"], rows, [28, 14, 22, 14, 12, 12, 16, 16],
          "Заявки Synergy за 3 года (скользящие годы до 7 декабря). «Настоящая заявка» = указан тип техники.")
    def tab(title, key, top, note):
        out = []
        for p, _, _ in CUTS + [("Итого", "", "")]:
            pass
        G = group([r for r in R if r["real"]], key)
        P = {p: group([r for r in R if r["real"] and r["period"] == p], key) for p, _, _ in CUTS}
        rows = []
        for k, c in sorted(G.items(), key=lambda kv: -kv[1]["all"])[:top]:
            row = [k, c["all"], c["won"], c["lost"], pc(c["won"], c["won"] + c["lost"])]
            for p, _, _ in CUTS:
                cc = P[p].get(k, Counter()); row += [cc["all"], cc["won"]]
            rows.append(row)
        sheet(title, ["", "Заявок за 3 года", "Сделок", "Провалов", "Конверсия от закрытых"] + sum([[f"{p[:2]} заявок", f"{p[:2]} сделок"] for p, _, _ in CUTS], []), rows, [38, 14, 10, 10, 14] + [12] * 6, note)
    tab("Источники", lambda r: nm("source", r["src"]) or "не указан", 30, "Откуда пришла заявка (поле «Источник»). Только заявки с типом техники.")
    tab("Техника", lambda r: nm("tt", r["tt"]), 40, "Какую технику спрашивали. Только настоящие заявки.")
    tab("Менеджеры", lambda r: nm("user", r["rs"]) or "не назначен", 40, "Ответственный менеджер заявки. Сделок = заявки на этапе «Сделка»; считается по текущему ответственному.")
    L = Counter(nm("loss", r["lr"]) or "не указана" for r in R if r["real"] and r["kind"] == "lost"); tl = sum(L.values())
    LP = {p: Counter(nm("loss", r["lr"]) or "не указана" for r in R if r["real"] and r["kind"] == "lost" and r["period"] == p) for p, _, _ in CUTS}
    sheet("Причины проигрыша", ["Причина", "Заявок", "Доля"] + [p for p, _, _ in CUTS], [[k, v, v / tl] + [LP[p][k] for p, _, _ in CUTS] for k, v in L.most_common(40)], [46, 12, 10, 22, 22, 22],
          "Причины проигрыша по настоящим заявкам (поле «Причина проигрыша»).")
    wb.save(path)


if __name__ == "__main__":
    main()
