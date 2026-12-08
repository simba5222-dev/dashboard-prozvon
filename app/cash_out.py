"""Исходящие из кассы: залоги и оплаты исполнителям по просьбам менеджеров в группе «ЗАЛОГИ 2.0» (Telegram).

Как это выглядит в группе (по переписке 16.11–08.12.2026):
  • менеджер отвечает на «Приход …» кассира и в конце пишет «Просьба отправить залог исполнителю / 30000р / +7952… сбер / ФИО»
    или «Просьба перевести оплату 13500 / +7 (911) … Яндекс банк» — это ПРОСЬБА выплатить;
  • кассир отвечает на просьбу «✅» — деньги отправлены;
  • когда исполнитель возвращает залог, менеджер отвечает на новый приход «Возврат залога» и даёт ссылку
    https://t.me/c/<группа>/<номер сообщения с просьбой> — так возврат привязывается к залогу.
Здесь только разбор текста; сохранение — scripts/load_zalogi_cash.py, показ — страница «Исходящие» (app/cash_ui.py).
"""
from __future__ import annotations

import re

REQUEST = re.compile(r"просьб\w*\s+(?:отправить|перевести|перечислить|выдать)\b(?P<rest>.*)", re.I | re.S)
REF = re.compile(r"t\.me/c/\d+/(\d+)", re.I)
CONFIRM = re.compile(r"^\s*(?:✅|✔️?|☑️?|готово|отправил\w*|перевел\w*|переведено|оплачено)\s*[.!]?\s*$", re.I)
BANKS = ("сбер", "тинькофф", "т-банк", "яндекс", "альфа", "втб", "райффайзен", "газпром", "открытие", "почта", "мтс")
PHONE = re.compile(r"(?:\+?7|8)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")


def parse_request(text: str) -> dict | None:
    """Просьба выплатить из ответа менеджера: вид, сумма, получатель. None — просьбы в тексте нет."""
    t = (text or "").strip()
    m = REQUEST.search(t)
    if not m:
        return None
    rest = m.group("rest")
    kind = "Залог исполнителю" if re.search(r"залог", t[m.start():m.start() + 60], re.I) else "Оплата исполнителю"
    flat = re.sub(r"\s+", " ", rest)
    # сумма — первое число ≥ 100 до телефона (в телефоне цифры идут подряд, не путаем)
    body = PHONE.sub(" ", flat)
    amt = None
    for n in re.finditer(r"(\d[\d ]{2,})\s*(?:р\b|₽|руб)?", body):
        v = re.sub(r"\s", "", n.group(1))
        if v.isdigit() and 100 <= int(v) <= 50_000_000:
            amt = float(v)
            break
    ph = PHONE.search(flat)
    phone = re.sub(r"\D", "", ph.group(0)) if ph else ""
    if phone.startswith("8") and len(phone) == 11:
        phone = "7" + phone[1:]
    bank = next((b for b in BANKS if b in flat.lower()), "")
    # ФИО получателя — последняя строка просьбы, если это слова (после телефона/банка)
    lines = [x.strip(" /|") for x in re.split(r"[\n/]+", rest) if x.strip(" /|")]
    name = next((x for x in reversed(lines) if re.fullmatch(r"[А-ЯЁA-Z][а-яёa-z\-]+(?:\s+[А-ЯЁA-Z][а-яёa-z.\-]*){1,3}", x) and not PHONE.search(x)), "")
    ex = re.search(r"исполнитель\s*[:\-]?\s*(.+?)(?:\(|\n|/|$)", t, re.I)
    head = re.split(r"просьб", t, flags=re.I)[0]
    return {"kind": kind, "amount": amt, "phone": phone, "bank": bank, "recipient": name,
            "executor": (ex.group(1).strip() if ex else ""), "about": re.sub(r"\s+", " ", head).strip(" /|")[:300]}


def ref_msg_id(text: str) -> int | None:
    """Номер сообщения, на которое ссылается «Возврат залога» (ссылка t.me/c/…/N)."""
    m = REF.search(text or "")
    return int(m.group(1)) if m else None


def is_confirm(text: str) -> bool:
    return bool(CONFIRM.match(text or ""))
