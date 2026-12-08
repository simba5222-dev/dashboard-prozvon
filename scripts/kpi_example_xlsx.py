#!/usr/bin/env python
"""Наглядный пример расчёта KPI Ткачевина: три месяца-сценария рядом, шаги по-русски. Делает data/kpi_example_tkachevin.xlsx."""
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
F = "Arial"; n = Font(name=F); b = Font(name=F, bold=True); blue = Font(name=F, color="0000FF")
hd = PatternFill("solid", fgColor="D9E1F2"); yel = PatternFill("solid", fgColor="FFF2CC"); gr = PatternFill("solid", fgColor="E2EFDA"); red = PatternFill("solid", fgColor="FCE4D6")
wrap = Alignment(wrap_text=True, vertical="top")
W = [0.30, 0.25, 0.15, 0.10, 0.10, 0.10]
NAMES = ["Компаний в портфеле", "Часы техники портфеля за месяц", "Доля компаний портфеля с повторным заказом", "Конверсия заявок в сделку", "Разговоры от 20 с в день", "Заполненность карточек портфеля"]
FLOOR = [5, 100, 0.20, 0.10, 30, 0.60]     # порог: ниже — 0 баллов
GOAL = [25, 1200, 0.60, 0.20, 40, 0.95]    # цель 3-го месяца: 100%
FM = ["0", "#,##0", "0%", "0%", "0", "0%"]
SC = {"Слабый месяц": ([10, 300, 0.25, 0.12, 32, 0.65], 9), "Средний месяц": ([18, 900, 0.42, 0.15, 38, 0.80], 12), "Хороший месяц": ([26, 1400, 0.62, 0.21, 41, 0.96], 20)}
PAR = dict(kpi=40000, fix=20000, gate=0.60, cap=1.2, delta=400, pool=0.30, share=0.25, one=3000)

wb = Workbook()
# ---- Лист 1: как это работает ----
H = wb.active; H.title = "Как это работает"
def c(ws, ref, v, font=n, fmt=None, fill=None, al=None):
    x = ws[ref]; x.value = v; x.font = font
    if fmt: x.number_format = fmt
    if fill: x.fill = fill
    if al: x.alignment = al
    return x
c(H, "A1", "Как считается премия Ткачевина: шаг за шагом", Font(name=F, bold=True, size=14))
steps = [
 "Шаг 1. У Ткачевина шесть показателей. У каждого свой ВЕС (важность): всего 100%. Самые важные — число компаний в портфеле (30%) и часы техники по этим компаниям (25%).",
 "Шаг 2. Для каждого показателя заранее заданы ПОРОГ и ЦЕЛЬ на месяц. Ниже порога — 0% выполнения, ровно цель — 100%, между ними — пропорционально. Выше цели можно получить до 120%.",
 "Шаг 3. Выполнение умножаем на вес — получаем БАЛЛ показателя. Сумма шести баллов — ИТОГОВЫЙ БАЛЛ месяца (100% = всё по цели).",
 "Шаг 4. KPI-премия = 40 000 ₽ × итоговый балл. Но если итоговый балл ниже 60%, KPI-премия не платится совсем (защита от «ничего не сделал, но немного набрал»).",
 "Шаг 5. Кроме KPI-премии есть ещё три части денег, они от KPI не зависят по формуле: фикс 20 000 ₽, разовые 3 000 ₽ за каждую новую компанию в портфеле и процент от дельты по часам портфеля.",
 "Шаг 6. Процент от дельты = часы портфеля × 400 ₽ дельты в час × 30% (пул на людей) × 25% (доля Ткачевина). Это единственная часть, которая растёт вместе с реальной прибылью компании.",
 "Шаг 7. Итого за месяц = фикс + KPI-премия + разовые + процент от дельты. На листе «Пример» это посчитано для трёх месяцев рядом: слабого, среднего и хорошего. Меняйте жёлтые ячейки и смотрите, что получится.",
 "Все суммы и пороги в примере — предложение, не решение. Цифры фактов в примере вымышленные, чтобы показать механику.",
]
for i, t in enumerate(steps, 3):
    c(H, f"A{i}", t, n, al=wrap); H.row_dimensions[i].height = 48
H.column_dimensions["A"].width = 130

# ---- Лист 2: пример ----
E = wb.create_sheet("Пример")
c(E, "A1", "Пример: месяц 3 программы, три варианта рядом", Font(name=F, bold=True, size=13))
c(E, "A2", "Жёлтые ячейки можно менять. Порог/цель — для 3-го месяца; в 1–2-м цели ниже (см. файл KPI_Ткачевин.xlsx).", n)
heads = ["Показатель", "Вес", "Порог (0%)", "Цель (100%)"]
for i, h in enumerate(heads, 1): c(E, f"{chr(64+i)}4", h, b, fill=hd, al=wrap)
cols = {}
col0 = 5
for si, name in enumerate(SC):
    cs = [chr(64 + col0 + 3 * si + k) for k in range(3)]   # факт, выполнение, балл
    cols[name] = cs
    c(E, f"{cs[0]}3", name, Font(name=F, bold=True, size=12), fill=hd)
    for k, h in enumerate(["Факт", "Выполнение", "Балл (вес × вып.)"]): c(E, f"{cs[k]}4", h, b, fill=hd, al=wrap)
for r, (nm, w, fl, g, fm) in enumerate(zip(NAMES, W, FLOOR, GOAL, FM), 5):
    c(E, f"A{r}", nm, n, al=wrap); c(E, f"B{r}", w, blue, "0%", yel); c(E, f"C{r}", fl, blue, fm, yel); c(E, f"D{r}", g, blue, fm, yel)
    for name, (facts, prev) in SC.items():
        f_, v_, s_ = cols[name]
        c(E, f"{f_}{r}", facts[r - 5], blue, fm, yel)
        c(E, f"{v_}{r}", f"=MIN(MAX(({f_}{r}-$C{r})/($D{r}-$C{r}),0),$B$22)", n, "0%")
        c(E, f"{s_}{r}", f"=$B{r}*{v_}{r}", n, "0.0%")
    E.row_dimensions[r].height = 30
c(E, "A11", "ИТОГОВЫЙ БАЛЛ", b)
for name in SC:
    f_, v_, s_ = cols[name]; c(E, f"{s_}11", f"=SUM({s_}5:{s_}10)", b, "0.0%", gr)
c(E, "B11", "=SUM(B5:B10)", b, "0%")
# параметры
c(E, "A13", "Параметры (общие для всех трёх вариантов)", b)
params = [("KPI-премия при 100%, ₽", PAR["kpi"], "#,##0"), ("Фикс, ₽ в месяц", PAR["fix"], "#,##0"), ("Порог выплаты KPI-премии", PAR["gate"], "0%"),
          ("Разовая выплата за компанию, ₽", PAR["one"], "#,##0"), ("Дельта на час техники, ₽", PAR["delta"], "#,##0"), ("Пул на людей, % дельты", PAR["pool"], "0%"),
          ("Доля Ткачевина в пуле", PAR["share"], "0%")]
prow = {}
for i, (t, v, fm) in enumerate(params, 14):
    c(E, f"A{i}", t); c(E, f"B{i}", v, blue, fm, yel); prow[t] = f"$B${i}"
c(E, "A21", "Потолок выполнения одного показателя", n); c(E, "B22", PAR["cap"], blue, "0%", yel); c(E, "A22", "Потолок выполнения одного показателя", n)
E["A21"].value = None
# деньги
c(E, "A24", "ДЕНЬГИ ЗА МЕСЯЦ, ₽", Font(name=F, bold=True, size=12))
c(E, "A25", "Компаний в портфеле на конец прошлого месяца", n)
labels = ["Фикс", "KPI-премия (0, если балл ниже порога выплаты)", "Разовые за новые компании", "Процент от дельты по портфелю", "ИТОГО Ткачевину", "Нынешняя выплата (для сравнения)", "Разница к нынешней"]
for i, t in enumerate(labels, 26): c(E, f"A{i}", t, b if i in (30,) else n)
for name, (facts, prev) in SC.items():
    f_, v_, s_ = cols[name]
    c(E, f"{f_}25", prev, blue, "0", yel)
    c(E, f"{f_}26", "=$B$15", n, "#,##0")
    c(E, f"{f_}27", f"=IF({s_}11>=$B$16,$B$14*{s_}11,0)", n, "#,##0")
    c(E, f"{f_}28", f"=MAX({f_}5-{f_}25,0)*$B$17", n, "#,##0")
    c(E, f"{f_}29", f"={f_}6*$B$18*$B$19*$B$20", n, "#,##0")
    c(E, f"{f_}30", f"=SUM({f_}26:{f_}29)", b, "#,##0", gr)
    c(E, f"{f_}31", 70000, blue, "#,##0", yel)
    c(E, f"{f_}32", f"={f_}30-{f_}31", n, "#,##0;[Red]-#,##0")
E.column_dimensions["A"].width = 52
for col in "BCD": E.column_dimensions[col].width = 12
for k in range(9): E.column_dimensions[chr(69 + k)].width = 14
E.freeze_panes = "B5"

# ---- Лист 3: разбор одного показателя ----
D = wb.create_sheet("Разбор на цифрах")
c(D, "A1", "Разбор «среднего» месяца по каждому показателю", Font(name=F, bold=True, size=13))
facts = SC["Средний месяц"][0]
y = 3
tot = 0.0
for nm, w, fl, g, fct, fm in zip(NAMES, W, FLOOR, GOAL, facts, FM):
    ex = min(max((fct - fl) / (g - fl), 0), 1.2); sc = w * ex; tot += sc
    def fmt(v, f): return (f"{v:.0%}" if "%" in f else f"{v:,.0f}").replace(",", " ")
    c(D, f"A{y}", nm, b)
    c(D, f"A{y+1}", f"Порог {fmt(fl, fm)} → 0%; цель {fmt(g, fm)} → 100%. Факт {fmt(fct, fm)}.", n)
    c(D, f"A{y+2}", f"Выполнение = ({fmt(fct, fm)} − {fmt(fl, fm)}) ÷ ({fmt(g, fm)} − {fmt(fl, fm)}) = {ex:.0%}. Балл = вес {w:.0%} × {ex:.0%} = {sc*100:.1f} из {w*100:.0f}.", n)
    y += 4
kp = PAR["kpi"] * tot if tot >= PAR["gate"] else 0
pf = facts[1] * PAR["delta"] * PAR["pool"] * PAR["share"]
one = max(facts[0] - SC["Средний месяц"][1], 0) * PAR["one"]
c(D, f"A{y}", f"Итоговый балл = {tot*100:.1f}% (выше порога 60%, значит KPI-премия платится).", b)
c(D, f"A{y+1}", f"KPI-премия = 40 000 × {tot:.1%} = {kp:,.0f} ₽.".replace(",", " "), n)
c(D, f"A{y+2}", f"Разовые: компаний стало {facts[0]} при {SC['Средний месяц'][1]} в прошлом месяце → {facts[0]-SC['Средний месяц'][1]} новых × 3 000 = {one:,.0f} ₽.".replace(",", " "), n)
c(D, f"A{y+3}", f"Процент от дельты: {facts[1]} ч × 400 ₽ × 30% × 25% = {pf:,.0f} ₽.".replace(",", " "), n)
c(D, f"A{y+4}", f"Фикс {PAR['fix']:,} ₽. ИТОГО = {PAR['fix']:,} + {kp:,.0f} + {one:,.0f} + {pf:,.0f} = {PAR['fix']+kp+one+pf:,.0f} ₽.".replace(",", " "), b)
D.column_dimensions["A"].width = 140
wb.save("/home/claude/dashboard/data/kpi_example_tkachevin.xlsx")
# сверка: итог по трём сценариям, в Python
for name, (fa, prev) in SC.items():
    t = sum(w * min(max((f - fl) / (g - fl), 0), 1.2) for w, fl, g, f in zip(W, FLOOR, GOAL, fa))
    k = PAR["kpi"] * t if t >= PAR["gate"] else 0
    tot = PAR["fix"] + k + max(fa[0] - prev, 0) * PAR["one"] + fa[1] * PAR["delta"] * PAR["pool"] * PAR["share"]
    print(f"{name}: балл {t:.1%}, KPI-премия {k:,.0f}, итого {tot:,.0f}")
