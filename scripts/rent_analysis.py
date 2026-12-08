#!/usr/bin/env python
"""Анализ реализаций 1С: часы и цена за час по типу техники, повторяющиеся компании; 2026 и 2025 (июнь–7 декабря).
Вход: data/motivation/rent_analysis.json (его делает выгрузка из 1С на офисе, только чтение). Выход — таблицы в stdout и Excel.
    .venv/bin/python scripts/rent_analysis.py --xlsx data/rent_analysis.xlsx
"""
import argparse, json, re, statistics as S
from collections import defaultdict, Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = [  # (тип, регулярка по нижнему регистру); порядок важен
    ("Подряд, работы (не почасовая аренда)", r"строительн|выборка|разборка|уборк|переуступк|машин и механизмов|монтажн|реконструкц|ремонт зданий"),
    ("Сопутствующее (ввоз, мед., прочее)", r"^\W*(ввоз|вывоз|доставка|мобилизац|демобилизац|предрейсов)|медицинск|питани|проживан|топлив|штраф"),
    ("Перевозка техники (трал, длинномер)", r"тра[лн]|длинномер|низкорам|перевозк|тягач"),
    ("Автокран", r"автокран|кран(?!о)"),
    ("Манипулятор", r"манипулятор|кму|кму"),
    ("Самосвал", r"самосвал|камаз|shacman|урал"),
    ("Экскаватор гусеничный", r"гусеничн\w+ экскаватор|экскаватор\w* hyundai|экскаватор\w* \w*hx|экскаватор\w* komatsu|экскаватор\w* doosan|экскаватор\w* volvo|экскаватор\w* cat|экскаватор\w* sany|экскаватор\w* hitachi"),
    ("Экскаватор колёсный", r"колесн\w+ экскаватор|колёсн\w+ экскаватор"),
    ("Экскаватор-погрузчик", r"экскаватор\w*[- ]погрузчик|jcb|case 570|мтз.?\s*экскаватор"),
    ("Мини-экскаватор", r"мини.?экскаватор|миниэкскаватор"),
    ("Экскаватор (прочий)", r"экскаватор"),
    ("Бульдозер", r"бульдозер"),
    ("Каток", r"каток|катка|катк"),
    ("Погрузчик", r"погрузчик|bobcat|бобкэт"),
    ("Автогрейдер", r"грейдер"),
    ("Подъёмник (автовышка)", r"подъ[её]мник|автовышк|вышк"),
    ("ДГУ / генератор", r"дгу|генератор|электростанц"),
    ("КДМ / коммунальная", r"кдм|коммунальн|подметаль|поливомоечн|комбинированн"),
    ("Бетон (миксер, насос)", r"бетон|миксер|смесител"),
    ("Эвакуатор / бортовой", r"эвакуатор|бортов|фургон"),
    ("Газель / пассажирский", r"газел"),
    ("Компрессор, ямобур, прочее оборудование", r"компрессор|ямобур|асфальтоукладчик|думпер|фреза|виброплит|сваебой|буров"),
    ("Прочая техника", r"."),
]
RX = [(t, re.compile(p)) for t, p in RULES]


def kind(text: str) -> str:
    t = text.lower()[:100]
    for name, rx in RX:
        if rx.search(t):
            return name
    return "Прочая техника"


def main() -> int:
    ap = argparse.ArgumentParser(); ap.add_argument("--xlsx"); ap.add_argument("--no-cz", action="store_true", help="убрать централизованных заказчиков (data/cz_list.json, по ИНН)"); a = ap.parse_args()
    d = json.load(open(ROOT / "data/motivation/rent_analysis.json")); CPS = {k: v for k, v in json.load(open(ROOT / "data/motivation/rent_cps.json")).items() if v}
    cz = {str(x["inn"]).strip() for x in json.load(open(ROOT / "data/cz_list.json"))} if a.no_cz else set()
    R = {}
    for y in ("2026", "2025"):
        rows = []
        for doc in d["docs"][y]:
            cp = CPS.get(doc["cp"], ["?", ""])
            if cp[1] in cz:
                continue
            for l in doc["lines"]:
                if not l["sum"] or not l["qty"]:
                    continue
                rows.append({"y": y, "date": doc["date"], "doc": doc["num"], "inn": cp[1] or doc["cp"], "cp": cp[0], "t": kind(l["text"]), "h": float(l["qty"]), "p": float(l["price"] or 0), "s": float(l["sum"])})
        R[y] = rows
    return R, a


HOURLY_EXCL = {"Подряд, работы (не почасовая аренда)", "Сопутствующее (ввоз, мед., прочее)", "Перевозка техники (трал, длинномер)", "Эвакуатор / бортовой"}


def is_hourly(r):
    return r["t"] not in HOURLY_EXCL and 500 <= r["p"] <= 15000


def report(R, a):
    out = {}
    # 1. по типам техники
    types = sorted({r["t"] for y in R for r in R[y]})
    T = []
    for t in types:
        row = {"t": t}
        for y in R:
            rr = [r for r in R[y] if r["t"] == t]
            hh = [x for x in rr if is_hourly(x)]
            h = sum(x["h"] for x in hh); s_h = sum(x["s"] for x in hh)
            rates = [x["p"] for x in rr if x["p"] > 0]
            row[y] = {"lines": len(rr), "h": h, "s": sum(x["s"] for x in rr), "rate": (s_h / h if h else 0), "med": (S.median(rates) if rates else 0),
                      "cos": len({x["inn"] for x in rr}), "hl": len(hh), "hmed": (S.median(x["h"] for x in hh) if hh else 0)}
        T.append(row)
    T.sort(key=lambda r: -r["2026"]["s"])
    out["types"] = T
    # 2. компании
    C = {}
    for y in R:
        m = defaultdict(lambda: {"docs": set(), "months": set(), "s": 0.0, "h": 0.0, "name": ""})
        for r in R[y]:
            if r["t"] in HOURLY_EXCL: pass
            e = m[r["inn"]]; e["docs"].add(r["doc"]); e["months"].add(r["date"][:7]); e["s"] += r["s"]; e["h"] += r["h"] if is_hourly(r) else 0; e["name"] = r["cp"]
        C[y] = m
    out["companies"] = C
    return out


def xlsx(O, R, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook(); F = "Arial"; hd = PatternFill("solid", fgColor="D9E1F2")
    def head(ws, row, vals):
        for i, v in enumerate(vals, 1):
            c = ws.cell(row, i, v); c.font = Font(name=F, bold=True); c.fill = hd
    w1 = wb.active; w1.title = "Типы техники"
    w1["A1"] = "Реализации 1С, 1 июня – 7 декабря: 2026 и 2025. Часы и ₽/час — только строки с почасовой ценой 500–15 000 ₽; перевозка (трал), подряд и сопутствующее — без часов."; w1["A1"].font = Font(name=F, bold=True)
    head(w1, 3, ["Тип", "Строк 2026", "Часов 2026", "₽/час 2026", "Выручка 2026, ₽", "Компаний 2026", "Строк 2025", "Часов 2025", "₽/час 2025", "Выручка 2025, ₽", "Компаний 2025", "Δ часов, %", "Δ ₽/час, %"])
    for i, r in enumerate(O["types"], 4):
        x, z = r["2026"], r["2025"]
        vals = [r["t"], x["lines"], round(x["h"]), round(x["rate"]), round(x["s"]), x["cos"], z["lines"], round(z["h"]), round(z["rate"]), round(z["s"]), z["cos"]]
        for j, v in enumerate(vals, 1): w1.cell(i, j, v).font = Font(name=F)
        w1.cell(i, 12, f'=IF(H{i}>0,C{i}/H{i}-1,"")').number_format = "0%"
        w1.cell(i, 13, f'=IF(AND(I{i}>0,D{i}>0),D{i}/I{i}-1,"")').number_format = "0%"
        for j in (2, 3, 4, 5, 7, 8, 9, 10): w1.cell(i, j).number_format = "#,##0"
    w1.column_dimensions["A"].width = 44
    for c in "BCDEFGHIJKLM": w1.column_dimensions[c].width = 15
    w2 = wb.create_sheet("Повторяющиеся компании")
    head(w2, 1, ["Компания", "ИНН/код", "Реализаций 2026", "Месяцев из 7 (2026)", "Выручка 2026, ₽", "Часов 2026", "Реализаций 2025", "Месяцев из 7 (2025)", "Выручка 2025, ₽", "Была в 2025", "Класс 2026"])
    C26, C25 = O["companies"]["2026"], O["companies"]["2025"]
    rows = sorted(C26.items(), key=lambda kv: -kv[1]["s"])[:150]
    for i, (k, e) in enumerate(rows, 2):
        n = len(e["docs"]); cls = "1 документ" if n == 1 else "2-3" if n <= 3 else "4-9" if n <= 9 else "10-29" if n <= 29 else "30+"
        p = C25.get(k)
        vals = [e["name"], k, n, len(e["months"]), round(e["s"]), round(e["h"]), len(p["docs"]) if p else 0, len(p["months"]) if p else 0, round(p["s"]) if p else 0, "да" if p else "нет", cls]
        for j, v in enumerate(vals, 1):
            c = w2.cell(i, j, v); c.font = Font(name=F)
            if j in (3, 4, 5, 6, 7, 8, 9): c.number_format = "#,##0"
    w2.column_dimensions["A"].width = 46
    for c in "BCDEFGHIJK": w2.column_dimensions[c].width = 16
    w3 = wb.create_sheet("Классы компаний")
    head(w3, 1, ["Класс по числу реализаций", "Компаний 2026", "Доля выручки 2026", "Выручка на компанию, ₽", "Часов на компанию", "Реализаций на компанию", "Компаний 2025", "Доля выручки 2025", "Дельта 300 ₽/ч на компанию", "Дельта 500 ₽/ч на компанию"])
    tot26 = sum(e["s"] for e in C26.values()); tot25 = sum(e["s"] for e in C25.values())
    for i, k in enumerate(("1 документ", "2-3", "4-9", "10-29", "30+"), 2):
        def sel(m):
            return [e for e in m.values() if (k == "1 документ" and len(e["docs"]) == 1) or (k == "2-3" and 2 <= len(e["docs"]) <= 3) or (k == "4-9" and 4 <= len(e["docs"]) <= 9) or (k == "10-29" and 10 <= len(e["docs"]) <= 29) or (k == "30+" and len(e["docs"]) >= 30)]
        a, b = sel(C26), sel(C25)
        n = max(len(a), 1)
        vals = [k, len(a), sum(e["s"] for e in a) / tot26, sum(e["s"] for e in a) / n, sum(e["h"] for e in a) / n, sum(len(e["docs"]) for e in a) / n, len(b), sum(e["s"] for e in b) / tot25]
        for j, v in enumerate(vals, 1): w3.cell(i, j, v).font = Font(name=F)
        for j in (3, 8): w3.cell(i, j).number_format = "0%"
        for j in (4, 5, 6): w3.cell(i, j).number_format = "#,##0"
        w3.cell(i, 9, f"=E{i}*300").number_format = "#,##0"; w3.cell(i, 10, f"=E{i}*500").number_format = "#,##0"
    w3.column_dimensions["A"].width = 28
    for c in "BCDEFGHIJ": w3.column_dimensions[c].width = 20
    wb.save(path)


if __name__ == "__main__":
    R, a = main()
    O = report(R, a)
    if a.xlsx:
        xlsx(O, R, a.xlsx)
    print("%-42s | %8s %9s %8s %7s | %8s %9s %8s %7s" % ("тип", "стр.26", "часы26", "₽/ч26", "комп26", "стр.25", "часы25", "₽/ч25", "комп25"))
    for r in O["types"]:
        x, z = r["2026"], r["2025"]
        print("%-42s | %8d %9.0f %8.0f %7d | %8d %9.0f %8.0f %7d" % (r["t"][:42], x["lines"], x["h"], x["rate"], x["cos"], z["lines"], z["h"], z["rate"], z["cos"]))
    for y in ("2026", "2025"):
        m = O["companies"][y]; tot = sum(e["s"] for e in m.values())
        print(y, "компаний", len(m), "выручка %.0f млн" % (tot / 1e6))
        b = Counter(); sh = Counter()
        for e in m.values():
            n = len(e["docs"]); k = "1 документ" if n == 1 else "2-3" if n <= 3 else "4-9" if n <= 9 else "10-29" if n <= 29 else "30+"
            b[k] += 1; sh[k] += e["s"]
        print("  по числу реализаций:", {k: (b[k], round(100 * sh[k] / tot)) for k in ("1 документ", "2-3", "4-9", "10-29", "30+")})
        mm = Counter(len(e["months"]) for e in m.values()); print("  активных месяцев из 7:", sorted(mm.items()))
        top = sorted(m.values(), key=lambda e: -e["s"]); print("  топ-20 даёт %.0f%%, топ-50 %.0f%%" % (100 * sum(e["s"] for e in top[:20]) / tot, 100 * sum(e["s"] for e in top[:50]) / tot))
    a_, b_ = set(O["companies"]["2025"]), set(O["companies"]["2026"])
    ra_ = sum(O["companies"]["2025"][i]["s"] for i in a_)
    print("были в 2025:", len(a_), "из них вернулись в 2026:", len(a_ & b_), "= %.0f%%; выручка вернувшихся в 2025: %.0f%%" % (100 * len(a_ & b_) / len(a_), 100 * sum(O["companies"]["2025"][i]["s"] for i in a_ & b_) / ra_))
    print("новых в 2026:", len(b_ - a_), "их доля выручки 2026: %.0f%%" % (100 * sum(O["companies"]["2026"][i]["s"] for i in b_ - a_) / sum(e["s"] for e in O["companies"]["2026"].values())))
