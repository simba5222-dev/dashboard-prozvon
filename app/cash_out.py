"""Исходящие из кассы: залоги и оплаты исполнителям по просьбам менеджеров в группе «ЗАЛОГИ 2.0» (Telegram).

Как это выглядит в группе (по переписке 08.06–08.12.2026, проверено на всех 614 сообщениях):
  • менеджер пишет «Просьба отправить залог исполнителю…», «Прошу перевести залог 23000…», «Просьба перевести оплату 13500…» —
    это ПРОСЬБА выплатить (сумма, телефон или карта, банк, ФИО); бывает как ответом на «Приход», так и отдельным сообщением;
  • кассир отвечает «✅» (иногда «✅ + 95 руб комиссия») — деньги отправлены;
  • когда исполнитель возвращает залог, менеджер отвечает на новый приход «Возврат залога» и даёт ссылку
    https://t.me/c/<группа>/<номер сообщения с просьбой> — так возврат привязывается к залогу.
Здесь только разбор текста; сохранение — scripts/load_zalogi_cash.py, показ — страница «Исходящие» (app/cash_ui.py).
"""
from __future__ import annotations

import re

REF = re.compile(r"t\.me/c/\d+/(\d+)", re.I)
CONFIRM = re.compile(r"^\s*(?:✅|✔️?|☑️?|готово\b|отправил\w*|перевел\w*|переведено|оплачено)", re.I)
COMMISSION = re.compile(r"(\d[\d ]*)\s*(?:руб\w*|р\b|₽)?\s*/?\s*комисси", re.I)
BANKS = ("сбер", "тинькофф", "т-банк", "т банк", "яндекс", "альфа", "втб", "райффайзен", "газпром", "открытие", "почта", "мтс", "юmoney", "юмани")
PHONE = re.compile(r"(?:\+?7|8)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")
CARD = re.compile(r"\b(?:\d{4}[\s\-]?){3}\d{4}\b")
DATE = re.compile(r"\b\d{1,2}\.\d{1,2}(?:\.\d{2,4})?\b")
TRIGGER = re.compile(r"(просьб\w*|прош[уе]\w*|просим|запрос\w*\s+на\s+отправк\w*|переведите|перевидите|отправьте|(?:отправить|перевести)\s+(?:залог|оплат\w*))", re.I)
ACTION = re.compile(r"(отправ\w*|перевест\w*|перечисл\w*|выдать|вернуть|залог)", re.I)


def _amount(text: str) -> float | None:
    """Сумма просьбы: число ≥100 без дат, телефонов, карт и ИНН; сначала «NNNр», потом число рядом со словом залог/оплату/перевести."""
    body = CARD.sub(" ", PHONE.sub(" ", DATE.sub(" ", text)))
    body = re.sub(r"инн\s*\d+", " ", body, flags=re.I)
    nums = []
    for n in re.finditer(r"(?<![\d.])(\d{1,3}(?:[  ]\d{3})+|\d+)\s*(р\b|₽|руб\w*)?", body):
        v = re.sub(r"\s", "", n.group(1))
        if v.isdigit() and 100 <= int(v) <= 50_000_000 and not re.fullmatch(r"20\d\d", v):
            nums.append((int(v), bool(n.group(2)), n.start()))
    if not nums:
        return None
    for v, with_r, _ in nums:
        if with_r:
            return float(v)
    near = re.search(r"(?:залог\w*|оплат\w*|перевести|отправить|вернуть)\W{0,12}(\d[\d ]*\d)", body, re.I)
    if near and near.group(1).replace(" ", "").isdigit():
        v = int(near.group(1).replace(" ", ""))
        if 100 <= v <= 50_000_000:
            return float(v)
    return float(nums[0][0])


def parse_request(text: str) -> dict | None:
    """Просьба выплатить из сообщения менеджера: вид, сумма, получатель. None — просьбы в тексте нет."""
    t = (text or "").strip()
    if not t or re.match(r"\W*(?:https?://\S+\s*)?возврат", t, re.I):
        return None                                           # возврат залога — не просьба
    asks_back = re.search(r"прош\w+\s+вернуть\s+залог\w*\s+заказчик", t, re.I)
    m = TRIGGER.search(t)
    starts_zalog = re.match(r"\W*залог\b", t, re.I)
    if not (m and ACTION.search(t[m.start():m.start() + 120])) and not starts_zalog:
        return None
    tail = t[m.start():m.start() + 120] if m else t[:120]
    has_money_target = bool(PHONE.search(t) or CARD.search(t) or any(b in t.lower() for b in BANKS))
    if not has_money_target and not re.search(r"исполнител", tail, re.I) and not starts_zalog:
        return None
    amt = _amount(t[m.start():] if m else t) or _amount(t)
    if starts_zalog and not m and not (amt and has_money_target):
        return None                                           # «Залог за работу…» без суммы и реквизитов — просто упоминание
    explains_payment = re.match(r"\W*(?:https?://\S+\s*)?(?:окончательн\w+\s+|частичн\w+\s+)?(?:до|пред)?оплат", t, re.I)   # «Оплата за работу…» — менеджер объясняет приход
    if asks_back:
        kind = "Возврат залога заказчику"
    elif explains_payment:
        kind = "Оплата исполнителю"
    elif re.search(r"залог", tail, re.I) or starts_zalog or re.search(r"залог\w*\s+(?:исполнител|за\b)", t, re.I) and not re.search(r"оплат", tail, re.I):
        kind = "Залог исполнителю"
    else:
        kind = "Оплата исполнителю"
    flat = re.sub(r"\s+", " ", t)
    ph = PHONE.search(flat)
    phone = re.sub(r"\D", "", ph.group(0)) if ph else ""
    if phone.startswith("8") and len(phone) == 11:
        phone = "7" + phone[1:]
    cd = CARD.search(flat)
    bank = next((b for b in BANKS if b in flat.lower()), "")
    lines = [x.strip(" /|") for x in re.split(r"[\n/]+", t) if x.strip(" /|")]
    name = next((x for x in reversed(lines) if re.fullmatch(r"[А-ЯЁA-Z][а-яёa-z\-]+(?:\s+[А-ЯЁA-Z][а-яёa-z.\-]*){1,3}", x) and not PHONE.search(x)
                 and not re.match(r"(?:заказчик|исполнитель|зак|исп)\b", x, re.I)), "")
    ex = re.search(r"(?<![а-яё])(?:исполнитель|исп)(?![а-яё])\.?\s*[:\-]?\s*(.+?)(?:\(|\n|/|\s{2,}|$)", t, re.I)
    head = re.split(r"просьб|прош[уе]", t, maxsplit=1, flags=re.I)[0]
    return {"kind": kind, "amount": amt, "phone": phone, "card": re.sub(r"\D", "", cd.group(0)) if cd else "", "bank": bank, "recipient": name,
            "executor": (ex.group(1).strip()[:60] if ex and len(re.sub(r"\D", "", ex.group(1))) < 8 else ""), "about": re.sub(r"\s+", " ", head or t).strip(" /|")[:300]}


def ref_msg_id(text: str) -> int | None:
    """Номер сообщения, на которое ссылается «Возврат залога» (ссылка t.me/c/…/N)."""
    m = REF.search(text or "")
    return int(m.group(1)) if m else None


def is_confirm(text: str) -> bool:
    return bool(CONFIRM.match(text or "")) and not re.search(r"\bне\b", text or "", re.I)


def commission(text: str) -> float | None:
    m = COMMISSION.search(text or "")
    return float(m.group(1).replace(" ", "")) if m and m.group(1).strip() else None
