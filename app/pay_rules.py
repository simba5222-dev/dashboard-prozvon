"""Что считается оплатой сделки (01.12.2026). Платёж проведён и входящий — оплата, КРОМЕ наличных, помеченных в описании:
  [ЗАЛОГ]  — залог: в оплату сделки не входит, пока его не зачтут (кнопка «Зачесть залог в оплату» убирает метку);
  [ДЕЛЬТА] — запись о дельте: сама дельта в оплату не входит, оплату заказчика закрывает отдельный «Приход по дельте» (Часы З × Ставка З).
Метки ставит страница «Наличные → Привязка к сделкам» (app/cash_ui.py). Это правило едино для пересчёта при разноске, таймера dashboard-deal-payments и переноса
остатка при закрытии периода: иначе залог то входил бы в сумму, то нет."""
from __future__ import annotations

NOT_PAID_MARKS = ("[ЗАЛОГ]", "[ДЕЛЬТА]")


def is_marked_not_paid(attrs: dict) -> bool:
    d = attrs.get("description") or ""
    return any(m in d for m in NOT_PAID_MARKS)


def counts_as_paid(attrs: dict) -> bool:
    return attrs.get("direction") == "income" and attrs.get("status") == "executed" and not is_marked_not_paid(attrs)
