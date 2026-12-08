"""Имя менеджера на странице «Наличные»: как в CRM, а не как записан в телефонной книге владельца.

Группа «ЗАЛОГИ 2.0» читается сессией владельца, поэтому имя отправителя — это имя контакта в его телефоне
(«Серега Быков Техноресурс», «Ваня Менеджер Техноресурс»). Telegram отдаёт номер телефона отправителя, а у менеджеров
номера лежат в таблице `managers` (из Synergy). Сопоставляем:
  1. по номеру (последние 10 цифр) среди активных менеджеров; если на номере несколько человек — по имени из телефонной книги
     («Женя» → Евгений);
  2. иначе по фамилии из имени контакта («Кирилл Ошурков»);
  3. иначе по имени, если оно среди активных менеджеров продаж единственное («Владислав Спецтехника» → Дружинин Владислав).
Не нашли — вернём пустую строку, страница покажет прежнее имя. Не менеджеры (кассир, помощник) так и остаются как есть.
"""
from __future__ import annotations

import re

NICK = {"женя": "евгений", "серега": "сергей", "серёга": "сергей", "серёжа": "сергей", "сережа": "сергей", "ваня": "иван", "саша": "александр",
        "влад": "владислав", "миша": "михаил", "дима": "дмитрий", "леша": "алексей", "лёша": "алексей", "андрюха": "андрей", "денчик": "денис",
        "коля": "николай", "паша": "павел", "артём": "артем", "тёма": "артем", "тема": "артем", "олежа": "олег"}
SALES = ("продажи", "ключевые_клиенты", "поиск", "прозвон")


def d10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def _tokens(name: str) -> list[str]:
    return [t.lower().replace("ё", "е") for t in re.findall(r"[A-Za-zА-Яа-яЁё]+", name or "")]


def _first_names(tg_name: str) -> set[str]:
    out = set()
    for t in _tokens(tg_name):
        out.add(NICK.get(t, t))
    return out


def resolve(managers: list[dict], tg_name: str, phone: str | None) -> str:
    """managers — строки с display_name, phone, active, dept. Возвращает «Фамилия Имя Отчество» как в CRM или ""."""
    act = [m for m in managers if m.get("active")]
    toks = set(_tokens(tg_name)) | {t.replace("ё", "е") for t in _first_names(tg_name)}

    def by_name(cands: list[dict]) -> list[dict]:
        hit = [m for m in cands if len(_tokens(m["display_name"])) >= 2 and _tokens(m["display_name"])[1] in toks]
        return hit

    p = d10(phone)
    if p:
        same = [m for m in act if d10(m.get("phone")) == p]
        if len({m["display_name"] for m in same}) == 1:
            return same[0]["display_name"].strip()
        if same:
            hit = by_name(same)
            if len({m["display_name"] for m in hit}) == 1:
                return hit[0]["display_name"].strip()
    sur = [m for m in act if _tokens(m["display_name"]) and _tokens(m["display_name"])[0] in _tokens(tg_name)]
    if len({m["display_name"] for m in sur}) == 1:
        return sur[0]["display_name"].strip()
    pool = [m for m in act if (m.get("dept") or "") in SALES]
    hit = by_name(pool)
    phone_known = bool(p) and any(d10(m.get("phone")) == p for m in act)
    if not phone_known and len({m["display_name"] for m in hit}) == 1:    # номер чужой/неизвестный, а имя среди продавцов единственное
        return hit[0]["display_name"].strip()
    return ""
