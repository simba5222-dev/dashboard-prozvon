"""Счёт на оплату в PDF по данным 1С (01.12.2026): внешний вид как у печатной формы 1С (образец: счёт ООО «БАСТИОН» №408).

Что берётся откуда:
  * из выгрузки счёта 1С (`scripts/office/onec_invoices.py`): номер, дата, сумма, строки (текст, количество, единица, цена, сумма, НДС),
    покупатель (название, ИНН, КПП, адрес), договор, наша организация (ИНН);
  * из `data/invoice_assets/orgs.json`: реквизиты и подписанты наших организаций (банк, БИК, счета, руководитель, бухгалтер, строка поставщика);
  * из `data/invoice_assets/`: общая шапка `banner.png`, у каждой организации свои печать (`image2.png`) и подпись (`image3.png`).
Печати и подписи чувствительны: лежат в `data/` (вне git), права 640. На юридическом документе ничего не угадываем: нет образца организации
(`UnknownOrg`) или нет обязательного поля (`MissingData`) — счёт не формируется, а вызывающий код сообщает об этом помощнику.
"""
from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table as _Table, TableStyle


def Table(*a, **k):
    """Таблица, прижатая к левому краю: по умолчанию reportlab центрирует её, и края с абзацами не совпадают."""
    t = _Table(*a, **k)
    t.hAlign = "LEFT"
    return t

ASSETS = Path(__file__).resolve().parents[1] / "data" / "invoice_assets"
FONT_DIRS = ["/usr/share/fonts/truetype/liberation", "/usr/share/fonts/liberation", "/usr/share/fonts/truetype/dejavu"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
W = 478   # ширина рабочей части, pt (как на печатной форме 1С)


class UnknownOrg(Exception):
    """Для нашей организации нет образца (реквизитов, печати, подписи): счёт не формируем."""


class MissingData(Exception):
    """В данных 1С нет обязательного поля (единица измерения, адрес покупателя…): счёт не формируем."""


def _fonts() -> tuple[str, str]:
    if "InvR" in pdfmetrics.getRegisteredFontNames():
        return "InvR", "InvB"
    for d in FONT_DIRS:
        r, b = Path(d) / "LiberationSans-Regular.ttf", Path(d) / "LiberationSans-Bold.ttf"
        if not (r.exists() and b.exists()):
            r, b = Path(d) / "DejaVuSans.ttf", Path(d) / "DejaVuSans-Bold.ttf"
        if r.exists() and b.exists():
            pdfmetrics.registerFont(TTFont("InvR", str(r)))
            pdfmetrics.registerFont(TTFont("InvB", str(b)))
            return "InvR", "InvB"
    raise RuntimeError("нет шрифта с кириллицей (Liberation Sans / DejaVu Sans)")


def orgs() -> dict[str, dict]:
    f = ASSETS / "orgs.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def money(x) -> str:
    d = Decimal(str(x)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return f"{d:,.2f}".replace(",", " ").replace(".", ",")


def qty(x) -> str:
    d = Decimal(str(x))
    return str(int(d)) if d == d.to_integral() else str(d.normalize()).replace(".", ",")


def long_date(iso: str) -> str:
    return f"{int(iso[8:10])} {MONTHS[int(iso[5:7]) - 1]} {int(iso[:4])} г."


def print_number(number: str) -> str:
    """«АВБП-000416» → «416»: на печатной форме 1С префикс и ведущие нули не показываются (проверено на счёте №416)."""
    m = re.search(r"(\d+)\s*$", number or "")
    return str(int(m.group(1))) if m else (number or "")


_UNITS_M = ["", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_UNITS_F = ["", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_TEENS = ["десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать"]
_TENS = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят", "девяносто"]
_HUND = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот"]


def _triplet(n: int, female: bool) -> str:
    out = [_HUND[n // 100]]
    t, u = (n // 10) % 10, n % 10
    if t == 1:
        out.append(_TEENS[u])
    else:
        out += [_TENS[t], (_UNITS_F if female else _UNITS_M)[u]]
    return " ".join(w for w in out if w)


def _form(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def amount_words(x) -> str:
    """Сумма прописью, как в печатной форме 1С: «Двадцать пять тысяч рублей 00 копеек»."""
    d = Decimal(str(x)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    rub, kop = int(d), int((d - int(d)) * 100)
    parts: list[str] = []
    for n, forms, female in ((rub // 10**9 % 1000, ("миллиард", "миллиарда", "миллиардов"), False),
                             (rub // 10**6 % 1000, ("миллион", "миллиона", "миллионов"), False),
                             (rub // 1000 % 1000, ("тысяча", "тысячи", "тысяч"), True)):
        if n:
            parts += [_triplet(n, female), _form(n, *forms)]
    if rub % 1000 or not parts:
        parts.append(_triplet(rub % 1000, False) or "ноль")
    text = " ".join(parts) + f" {_form(rub, 'рубль', 'рубля', 'рублей')} {kop:02d} копеек"
    return text[0].upper() + text[1:]


def _vat(lines: list[dict], vat_included: bool) -> tuple[str, str]:
    total_vat = sum(float(l.get("vat") or 0) for l in lines)
    if not vat_included or total_vat <= 0:
        return "Без налога (НДС)", "-"
    rate = next((re.sub(r"\D", "", str(l.get("vat_rate") or "")) for l in lines if l.get("vat")), "")
    return f"В том числе НДС {rate}%:", money(total_vat)


def render(inv: dict, out_path: str | Path) -> Path:
    """Формирует PDF счёта. `inv` — запись выгрузки 1С (строки обязаны иметь unit; покупатель — cp_full_name/cp_address)."""
    org = orgs().get(str(inv.get("org_inn")))
    if not org or not (ASSETS / org["key"] / "image2.png").exists() or not (ASSETS / org["key"] / "image3.png").exists():
        raise UnknownOrg(f"нет образца для организации {inv.get('org_name')} ({inv.get('org_inn')})")
    lines = inv.get("lines") or []
    if not lines:
        raise MissingData("в счёте нет строк")
    if any(not l.get("unit") for l in lines):
        raise MissingData("у строки счёта нет единицы измерения")
    if not inv.get("cp_address"):
        raise MissingData("нет адреса покупателя")
    R, B = _fonts()
    base = ParagraphStyle("b", fontName=R, fontSize=8.5, leading=10.5)
    small = ParagraphStyle("s", parent=base, fontSize=7, leading=8.5)
    bold = ParagraphStyle("bd", parent=base, fontName=B)
    right = ParagraphStyle("r", parent=base, alignment=TA_RIGHT)
    rightb = ParagraphStyle("rb", parent=right, fontName=B)
    center = ParagraphStyle("c", parent=base, alignment=TA_CENTER)
    centerb = ParagraphStyle("cb", parent=center, fontName=B)
    title = ParagraphStyle("t", parent=base, fontName=B, fontSize=13, leading=16)

    def P(t, s=base):
        return Paragraph(str(t).replace("&", "&amp;").replace("<", "&lt;"), s)

    def H(markup, s=base):       # разметка из наших же констант
        return Paragraph(markup, s)

    total = sum(Decimal(str(l.get("sum") or 0)) for l in lines)
    story: list = []
    ban = ASSETS / "banner.png"
    if ban.exists():
        story += [Image(str(ban), width=535, height=535 * 1011 / 5729, hAlign="LEFT"), Spacer(1, 14)]

    line = colors.black
    bank = Table([
        [P(org["bank"]), "", P("БИК"), P(org["bik"])],
        [P("Банк получателя", small), "", P("Сч. №"), P(org["corr"])],
        [P(f"ИНН  {org['inn']}"), P(f"КПП  {org['kpp']}"), P("Сч. №"), P(org["account"])],
        [P(org["name"]), "", "", ""],
        [P("Получатель", small), "", "", ""],
    ], colWidths=[180, 110, 38, 150])
    bank.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, line), ("LINEABOVE", (0, 2), (-1, 2), 0.7, line), ("LINEAFTER", (1, 0), (1, 4), 0.7, line),
        ("LINEAFTER", (2, 0), (2, 4), 0.7, line), ("LINEBELOW", (2, 0), (3, 0), 0.7, line), ("LINEAFTER", (0, 2), (0, 2), 0.7, line),
        ("SPAN", (0, 0), (1, 0)), ("SPAN", (0, 1), (1, 1)), ("SPAN", (0, 3), (1, 3)), ("SPAN", (0, 4), (1, 4)), ("SPAN", (2, 3), (3, 4)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2), ("LEFTPADDING", (0, 0), (-1, -1), 3),
    ]))
    story += [bank, Spacer(1, 16), P(f"Счет на оплату № {print_number(inv.get('number'))} от {long_date(inv['date'])}", title), Spacer(1, 4)]
    rule = Table([[""]], colWidths=[W], rowHeights=[2])
    rule.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, 0), 1.1, line)]))
    story += [rule, Spacer(1, 6)]

    buyer = inv.get("cp_full_name") or inv.get("cp_name") or ""
    buyer_line = f"{buyer}, ИНН {inv.get('cp_inn') or ''}" + (f", КПП {inv['cp_kpp']}" if inv.get("cp_kpp") else "") + f", {inv['cp_address']}"
    who = Table([[H("Поставщик<br/>(Исполнитель):"), P(org["supplier_line"], bold)],
                 [H("Покупатель<br/>(Заказчик):"), P(buyer_line, bold)],
                 [P("Основание:"), P(inv.get("contract") or "")]], colWidths=[70, W - 70])
    who.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story += [who, Spacer(1, 4)]

    rows = [[P("№", centerb), P("Товары (работы, услуги)", centerb), P("Кол-во", centerb), P("Ед.", centerb), P("Цена", centerb), P("Сумма", centerb)]]
    for i, l in enumerate(lines, 1):
        rows.append([P(i, center), P(l.get("text") or ""), P(qty(l.get("qty") or 0), right), P(l["unit"], center), P(money(l.get("price") or 0), right), P(money(l.get("sum") or 0), right)])
    items = Table(rows, colWidths=[24, 232, 46, 34, 70, 72], repeatRows=1)
    items.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, line), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    story += [items, Spacer(1, 6)]

    vat_label, vat_val = _vat(lines, bool(inv.get("vat_included", True)))
    tot = Table([[P("Итого:", rightb), P(money(total), rightb)], [P(vat_label, rightb), P(vat_val, rightb)], [P("Всего к оплате:", rightb), P(money(total), rightb)]],
                colWidths=[W - 72, 72])
    tot.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    story += [tot, Spacer(1, 4), P(f"Всего наименований {len(lines)}, на сумму {money(total)} руб."), P(amount_words(total), bold), Spacer(1, 6)]

    sign, stamp = ASSETS / org["key"] / "image3.png", ASSETS / org["key"] / "image2.png"
    def sig():
        return Image(str(sign), width=70, height=70 * 304 / 1165)
    names = Table([[P("Руководитель", bold), sig(), P(org["director"], small), P("Бухгалтер", bold), sig(), P(org["accountant"], small)]],
                  colWidths=[74, 72, 94, 62, 72, 104])
    names.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LINEBELOW", (1, 0), (2, 0), 0.7, line), ("LINEBELOW", (4, 0), (5, 0), 0.7, line), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    rule2 = Table([[""]], colWidths=[W], rowHeights=[2])
    rule2.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, 0), 1.1, line)]))
    story.append(KeepTogether([rule2, Spacer(1, 18), names, Spacer(1, 4), Image(str(stamp), width=95, height=95 * 687 / 725, hAlign="LEFT")]))

    doc = SimpleDocTemplate(str(out_path), pagesize=A4, leftMargin=36, rightMargin=24, topMargin=26, bottomMargin=24,
                            title=f"Счет на оплату № {print_number(inv.get('number'))}", author=org["name"])
    doc.build(story)
    return Path(out_path)
