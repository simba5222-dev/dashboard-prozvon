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


def _money(s: str) -> float | None:
    s = re.sub(r"[\s\xa0]", "", s or "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_invoice_text(text: str) -> dict[str, Any]:
    """Из текста счёта (pdftotext) → номер, дата, покупатель (название, ИНН), итог."""
    t = text or ""
    num = re.search(r"Сч[её]т\s+на\s+оплату\s*№\s*([\w\-/]+)\s+от\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})", t, flags=re.I)
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    date = ""
    if num and num.group(3).lower() in months:
        date = f"{num.group(4)}-{months.index(num.group(3).lower()) + 1:02d}-{int(num.group(2)):02d}"
    buyer = re.search(r"Покупатель[^\n]*?\s{2,}(.+?),\s*ИНН\s*(\d{10}|\d{12})", t, flags=re.S)
    total = re.search(r"Всего\s+к\s+оплате:?\s*([\d\s\xa0]+[,.]\d{2})", t)
    return {"number": num.group(1) if num else "", "date": date,
            "buyer_name": re.sub(r"\s+", " ", buyer.group(1)).strip() if buyer else "",
            "buyer_inn": buyer.group(2) if buyer else "",
            "total": _money(total.group(1)) if total else None}


def find_invoice(rows: list[tuple], number: str, date: str) -> tuple | None:
    """Счёт в кэше CRM по номеру из PDF («2989») и дате. Номер в CRM — «СКБП-002989», сравниваем числа."""
    want = _digits(number).lstrip("0")
    for r in rows:   # r = (id, number, issued, payer_inn, deal_id, amount)
        if r[2] == date and _digits(r[1]).lstrip("0") == want:
            return r
    return None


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
        warn.append(f"сумма счёта {tot:,.2f} ₽, а в сделке {exp:,.2f} ₽ (кол-во × цена)".replace(",", " "))
    return not bad, bad, warn
