"""Проверка счёта, который помощник приложила к запросу (25.11.2026).

Помощники тоже ошибаются и могут приложить счёт другого клиента, поэтому перед тем как привязать счёт к сделке
и отправить менеджеру, сверяем его с самой сделкой. Модуль чистый (без сети): текст PDF и сведения о сделке
приходят параметрами, поэтому он целиком покрыт тестами.

Жёсткие проверки (счёт не привязываем и менеджеру не шлём):
- счёт не читается (скан без текста) или в нём нет ИНН покупателя;
- ИНН покупателя не совпадает ни с ИНН компании сделки, ни с «ИНН З» из описания сделки;
- счёт не найден в CRM (по номеру и дате) — привязывать нечего;
- счёт в CRM уже привязан к другой сделке.
Мягкая (только предупреждение, привязка идёт): сумма счёта не равна «кол-во ед × цена» сделки: счёт может быть
предоплатой или частью.
"""
from __future__ import annotations

import re
from typing import Any

OUR_INN = "7811634064"   # ИНН «СК Техноресурс»: это поставщик, не покупатель


def _digits(x: Any) -> str:
    return re.sub(r"\D", "", str(x or ""))


def _rub(v: float) -> str:
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def _money(s: str) -> float | None:
    s = re.sub(r"[\s\xa0]", "", s or "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_invoice_text(text: str) -> dict[str, Any]:
    """Из текста счёта (pdftotext) → номер, дата, покупатель (название, ИНН), итог."""
    t = text or ""
    num = re.search(r"Сч[её]т\s+на\s+оплату\s*№\s*([\w\-/]+)\s+от\s+(\d{1,2})[\s.]+([а-яё]+|\d{2})[\s.]+(\d{4})", t, flags=re.I)
    date = _date(num.group(2), num.group(3), num.group(4)) if num else ""
    buyer = re.search(r"Покупатель\b[^\n]*?[\s:)]+(.+?),\s*ИНН\s*(\d{10}|\d{12})", t, flags=re.S)
    total = re.search(r"Всего\s+к\s+оплате:?\s*([\d\s\xa0]+[,.]\d{2})", t)
    return {"number": num.group(1) if num else "", "date": date,
            "buyer_name": re.sub(r"\s+", " ", buyer.group(1)).strip() if buyer else "",
            "buyer_inn": buyer.group(2) if buyer else "",
            "total": _money(total.group(1)) if total else None}


def find_invoice(rows: list[tuple], number: str, date: str, buyer_inn: str = "") -> tuple | None:
    """Счёт в кэше CRM по номеру из PDF («2989») и дате. Номер в CRM — «СКБП-002989», сравниваем числа.

    Цифры совпадают у счетов с разными префиксами (счета двух наших организаций в один день). Тогда выбираем тот, у
    которого плательщик — покупатель из файла; если и так не один — не угадываем (None: пусть разберёт человек)."""
    want = _digits(number).lstrip("0")
    if not want:
        return None
    hits = [r for r in rows if r[2] == date and _digits(r[1]).lstrip("0") == want]   # r = (id, number, issued, payer_inn, deal_id, amount)
    if len(hits) > 1 and buyer_inn:
        hits = [r for r in hits if _digits(r[3]) == _digits(buyer_inn)] or hits
    return hits[0] if len(hits) == 1 else None


def verify(parsed: dict[str, Any], crm_invoice: tuple | None, deal: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """deal: {'number', 'inns': set[str], 'client': str, 'expected_total': float|None, 'id'}.
    Возвращает (можно ли привязывать, причины отказа, предупреждения)."""
    bad: list[str] = []
    warn: list[str] = []
    if not parsed.get("number"):
        bad.append("не смог прочитать номер счёта (похоже, скан без текста)")
    buyer = parsed.get("buyer_inn") or ""
    if not buyer:
        bad.append("в счёте не нашёл ИНН покупателя")
    elif buyer == OUR_INN:
        bad.append("это документ ПОСТАВЩИКА на нашу компанию (покупатель — СК Техноресурс), а нужен счёт клиенту")
    elif deal["inns"] and buyer not in deal["inns"]:
        bad.append(f"покупатель в счёте — {parsed.get('buyer_name') or '?'} (ИНН {buyer}), "
                   f"а клиент сделки — {deal['client'] or '?'} (ИНН {', '.join(sorted(deal['inns']))})")
    elif not deal["inns"]:
        bad.append("в сделке нет ИНН клиента, сверить покупателя нечем")
    if parsed.get("number") and crm_invoice is None:
        bad.append("такого счёта нет в CRM (проверил по номеру и дате) — привязывать нечего")
    elif crm_invoice is not None:
        if crm_invoice[3] and buyer and _digits(crm_invoice[3]) != buyer:
            bad.append(f"плательщик счёта в CRM (ИНН {crm_invoice[3]}) не совпадает с ИНН в файле ({buyer})")
        if crm_invoice[4] and str(crm_invoice[4]) != str(deal["id"]):
            bad.append("этот счёт в CRM уже привязан к другой сделке")
    exp, tot = deal.get("expected_total"), parsed.get("total")
    if exp and tot and abs(exp - tot) > 1:
        warn.append(f"сумма счёта {_rub(tot)}, а в запросе {_rub(exp)}")
    return not bad, bad, warn


# ───────────── УПД (реализация) ─────────────

_MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]


def _date(day: str, month: str, year: str) -> str:
    if month.isdigit():
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return f"{year}-{_MONTHS.index(month.lower()) + 1:02d}-{int(day):02d}" if month.lower() in _MONTHS else ""


_UPD_NO = re.compile(r"№\s*([\w\-/]+)\s+от\s+(\d{1,2})[\s.]+([а-яё]+|\d{2})[\s.]+(\d{4})", re.I)
_LAST_MONEY = re.compile(r"\d[\d\s\xa0]*[,.]\d{2}(?!\d)")


def parse_upd_text(text: str) -> dict[str, Any]:
    """УПД из 1С (печатная форма): «Счет-фактура № N от D», «ИНН/КПП покупателя», «Всего к оплате».

    Номер ищем по трём привычным заголовкам (строка «Счёт-фактура №…», «Универсальный передаточный документ, №…»,
    «Документ об отгрузке … №… от …»); сумма — ПОСЛЕДНЕЕ число строки «Всего к оплате (9)»: там идут
    «стоимость без налога», «налог», «стоимость с налогом», а сверять надо с последней (иначе при НДС всегда ложное
    предупреждение). Проверено на настоящем УПД поставщика (скан → распознавание), 26.11.2026."""
    t = text or ""
    m = None
    for head in (r"Сч[её]т-фактура", r"Универсальный\s+передаточный\s+документ", r"Документ\s+об\s+отгрузке"):
        h = re.search(head, t, flags=re.I)
        if h:
            m = _UPD_NO.search(t, h.start())
            if m and m.start() - h.start() < 160:
                break
            m = None
    m = m or _UPD_NO.search(t)
    buyer_inn = re.search(r"ИНН\s*/\s*КПП\s+покупателя[^\d]{0,40}(\d{10}|\d{12})", t, flags=re.I)
    buyer = re.search(r"Покупатель:\s*(.+?)\s*\(6\)", t, flags=re.S)
    total = None
    line = re.search(r"Всего\s+к\s+оплате[^\n]*", t)
    if line:
        nums = [x for x in _LAST_MONEY.findall(re.sub(r"\(\d+\)", " ", line.group(0)))]
        total = _money(nums[-1]) if nums else None
    return {"number": m.group(1) if m else "", "date": _date(m.group(2), m.group(3), m.group(4)) if m else "",
            "buyer_name": re.sub(r"\s+", " ", buyer.group(1)).strip() if buyer else "",
            "buyer_inn": buyer_inn.group(1) if buyer_inn else "", "total": total}


def verify_upd(parsed: dict[str, Any], deal: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """УПД против сделки. Жёстко: читается номер/дата, ИНН покупателя совпал с клиентом сделки.
    Мягко: сумма не равна «часы × цена» сделки."""
    bad: list[str] = []
    warn: list[str] = []
    if not parsed.get("number") or not parsed.get("date"):
        bad.append("не смог прочитать номер и дату УПД (нужен PDF с текстом из 1С, не скан)")
    buyer = parsed.get("buyer_inn") or ""
    if not buyer:
        bad.append("в УПД не нашёл ИНН покупателя")
    elif buyer == OUR_INN:
        bad.append("это УПД ПОСТАВЩИКА на нашу компанию (покупатель — СК Техноресурс), а нужен УПД клиенту")
    elif not deal["inns"]:
        bad.append("в сделке нет ИНН клиента, сверить покупателя нечем")
    elif buyer not in deal["inns"]:
        bad.append(f"покупатель в УПД — {parsed.get('buyer_name') or '?'} (ИНН {buyer}), "
                   f"а клиент сделки — {deal['client'] or '?'} (ИНН {', '.join(sorted(deal['inns']))})")
    exp, tot = deal.get("expected_total"), parsed.get("total")
    if exp and tot and abs(exp - tot) > 1:
        warn.append(f"сумма УПД {_rub(tot)}, а в сделке {_rub(exp)} (часы × цена)")
    return not bad, bad, warn
