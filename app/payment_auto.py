"""Автопривязка входящего платежа к сделкам (08.12.2026, просьба владельца).

Цепочка: платёж → в назначении «Счёт на оплату № 3070 от 07 декабря 2026» → счёт 1С (inv_cache) того же плательщика →
сделка счёта (помощник привязал) → её сделки на перевозку (таблица freight_deals) → суммы сделок = сумме счёта = сумме платежа.
Разносим только когда ВСЁ сошлось; любое сомнение — платёж остаётся людям, а причина пишется в план.

Режимы `DASH_PAYMENT_AUTO`: off — выключено; show — считает план и сообщает владельцу, ничего не пишет; on — разносит
через ту же `payments_ui._allocate`, что и кнопка на странице (с откатом при сбое, отмена — кнопкой «Отменить разноску»).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

logger = logging.getLogger("payment_auto")
MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6, "июля": 7, "августа": 8,
          "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
REF = re.compile(r"сч[её]т[^№]{0,25}№\s*(\d+)\s*от\s*(\d{1,2})[ .](\w+)[ .]\s*(\d{4})", re.I)
EPS = 0.01


def parse_invoice_ref(purpose: str) -> tuple[int, str] | None:
    """(номер счёта числом, дата ГГГГ-ММ-ДД) из назначения платежа; нет ссылки на счёт — None."""
    m = REF.search(purpose or "")
    if not m:
        return None
    num, day, mon, year = int(m.group(1)), int(m.group(2)), m.group(3).lower(), int(m.group(4))
    month = MONTHS.get(mon) or (int(mon) if mon.isdigit() else 0)
    if not 1 <= month <= 12:
        return None
    return num, f"{year:04d}-{month:02d}-{day:02d}"


def _num(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", ".").replace("\xa0", "").replace(" ", ""))
    except (TypeError, ValueError):
        return None


def _digits(number: str) -> int | None:
    d = re.sub(r"\D", "", number or "")
    return int(d) if d else None


def find_invoice(conn: sqlite3.Connection, pay: sqlite3.Row | dict) -> tuple[sqlite3.Row | None, str]:
    ref = parse_invoice_ref(pay["purpose"])
    if not ref:
        return None, "в назначении нет ссылки на счёт"
    num, date = ref
    rows = [r for r in conn.execute("SELECT * FROM inv_cache WHERE payer_inn = ? AND issued = ?", (pay["payer_inn"], date)).fetchall()
            if _digits(r["number"]) == num]
    if not rows:
        return None, f"счёт № {num} от {date} этого плательщика не найден"
    if len(rows) > 1:
        return None, f"счетов № {num} от {date} несколько"
    return rows[0], ""


def freight_set(conn: sqlite3.Connection, parent_id: str, invoice_issued: str) -> list[dict]:
    """Сделки на перевозку основной сделки: берём последний набор (повторный запрос заменяет прежний), созданный не позже дня счёта."""
    rows = conn.execute("SELECT parent_deal_id, trip_no, child_deal_id, child_number, at FROM freight_deals "
                        "WHERE (parent_deal_id = ? OR parent_deal_id LIKE ?) AND status = 'created' ORDER BY at", (parent_id, parent_id + "#%")).fetchall()
    sets: dict[str, list] = {}
    for r in rows:
        sets.setdefault(r["parent_deal_id"], []).append(r)
    ok = {k: v for k, v in sets.items() if str(v[0]["at"])[:10] <= invoice_issued}   # `at` в UTC, день счёта по Москве — запас в сутки ниже
    if not ok:
        ok = sets
    if not ok:
        return []
    last = max(ok, key=lambda k: str(ok[k][0]["at"]))
    return [{"deal_id": r["child_deal_id"], "number": r["child_number"]} for r in sorted(ok[last], key=lambda r: r["trip_no"])]


def deal_due(cl: Any, deal_id: str, child: bool) -> tuple[float | None, dict]:
    a = (cl.get(f"deals/{deal_id}")["data"] or {}).get("attributes") or {}
    cu = a.get("customs") or {}
    rate, qty = _num(cu.get("custom-83")), _num(cu.get("custom-27801"))
    if child and (qty is None or qty <= 0):   # сделка на перевозку = один рейс; после очистки полей запроса «кол-во ед» читается как 0
        qty = 1.0
    due = round(rate * qty, 2) if rate is not None and qty is not None else None
    return due, {"number": a.get("number"), "paid": _num(cu.get("custom-30778")) or 0.0}


def request_service_sum(conn: sqlite3.Connection, parent_id: str, invoice_issued: str) -> float | None:
    """Сумма услуги основной сделки из текста последнего запроса счёта (поля запроса в сделке после обработки очищаются)."""
    for r in conn.execute("SELECT text FROM invoice_requests WHERE deal_id = ? AND status = 'sent' ORDER BY id DESC", (parent_id,)).fetchall():
        m = re.search(r"Сумма за услугу:\s*([\d\s\xa0]+(?:[.,]\d+)?)\s*₽", r["text"] or "")
        if m:
            return _num(m.group(1))
    return None


def plan(conn: sqlite3.Connection, cl: Any, pay: sqlite3.Row | dict) -> dict:
    """{'ok': True, 'parts': [...], 'invoice': {...}, 'note': ...} или {'ok': False, 'why': причина}."""
    def no(why: str) -> dict:
        return {"ok": False, "why": why}
    if pay["direction"] != "income" or pay["deal_id"]:
        return no("платёж не входящий или уже привязан")
    inv, why = find_invoice(conn, pay)
    if not inv:
        return no(why)
    if not inv["deal_id"]:
        return no(f"счёт {inv['number']} не привязан к сделке — привяжите на странице «Счета»")
    amount, inv_amount = round(float(pay["amount"]), 2), round(float(inv["amount"]), 2)
    if abs(amount - inv_amount) > EPS:
        return no(f"сумма платежа {amount:,.2f} ₽ не равна сумме счёта {inv_amount:,.2f} ₽ (частичная оплата — разносят люди)".replace(",", " "))
    if abs(float(inv["balance"] if inv["balance"] is not None else inv_amount) - inv_amount) > EPS:
        return no("по счёту уже есть оплата")
    kids = freight_set(conn, str(inv["deal_id"]), str(inv["issued"]))
    parts, total = [], 0.0
    for deal_id, number, child in [(str(inv["deal_id"]), inv["deal_number"], False)] + [(k["deal_id"], k["number"], True) for k in kids]:
        due, info = deal_due(cl, deal_id, child)
        if due is None and not child:   # у основной сделки поля запроса уже очищены — берём сумму из текста запроса
            due = request_service_sum(conn, deal_id, str(inv["issued"]))
        if due is None:
            return no(f"в сделке №{info.get('number') or number} нет количества или «Ставки З»")
        if info["paid"]:
            return no(f"по сделке №{info.get('number') or number} уже есть платежи ({info['paid']:,.0f} ₽)".replace(",", " "))
        parts.append({"deal_id": deal_id, "number": str(info.get("number") or number), "amount": due,
                      **({"invoice_id": str(inv["id"]), "invoice_number": inv["number"]} if not child else {})})
        total += due
    if abs(total - inv_amount) > EPS:
        return no("суммы сделок (" + " + ".join(f"{p['amount']:,.0f}" for p in parts).replace(",", " ") + f" = {total:,.0f} ₽) не сошлись со счётом {inv_amount:,.0f} ₽".replace(",", " "))
    return {"ok": True, "parts": parts, "invoice": {"id": str(inv["id"]), "number": inv["number"], "amount": inv_amount},
            "note": f"счёт {inv['number']}: " + ", ".join(f"№{p['number']} — {p['amount']:,.0f} ₽".replace(",", " ") for p in parts)}
