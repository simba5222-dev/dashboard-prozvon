"""Контроль «Остаток руб З» → статус сделки (алгоритм владельца 09.12.2026).

  «Остаток руб З» < 0 при любом статусе, кроме «ДОЛГ !!!» → «ДОЛГ !!!» (4173), даже если оплаты не было;
  статус «ДОЛГ !!!» и остаток ≥ 0 («Сумма З» > 0, «Сумма платежей» заполнена) → «Оплачено» (4130).
Цепочка статусов: «Счет выставлен» (запрос счёта; наработки ещё нет, остаток 0) → «Оплачено» (платёж разнесён) →
«ДОЛГ !!!» (наработка пошла, остаток отрицательный). Уточнение владельца 10.12.2026: долг ставится и без оплаты.
У сделки без платежей «Сумма платежей» должна быть 0, а не пустой: пустая даёт в CRM остаток +Сумма З (дефект формулы),
долг тогда не ставится. Поэтому prepare() сам пишет 0 в пустое поле сделки без платежей.
Архивные сделки из 1С («1С … стр.») не трогаем — платежи по ним в Synergy не привязаны.

Когда проверяем: (1) сразу после правки сделки (вебхук «сделка изменена» → schedule(): менеджер проставил наработку →
«Часы З» → «Сумма З» → «Остаток руб З»; ждём 30 с тишины, пока формулы CRM пересчитаются) и (2) страховка — таймер
scripts/debt_status.py по последним изменённым сделкам. Остаток читаем из CRM как есть, формулу не пересчитываем.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app.period_close import STATUS_DEBT, STATUS_PAID, rel_id, set_status

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "data" / "debt_status_log.jsonl"
DELAY = 30.0   # секунд тишины после последней правки сделки

BAL, SUM, PAID = "custom-12012", "custom-11983", "custom-30778"
LOG = ROOT / "data" / "debt_status_log.jsonl"
ARCHIVE = re.compile(r"^\s*1С\s+\S+\s+стр\.", re.I)
EPS = 0.005


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def decide(deal: dict) -> str | None:
    """Новый статус или None (ничего не делать)."""
    a = deal["attributes"]
    cu = a.get("customs") or {}
    bal, total = _num(cu.get(BAL)), _num(cu.get(SUM))
    if bal is None or ARCHIVE.match(a.get("name") or ""):
        return None
    cur = rel_id(deal, "status")
    if bal < -EPS and cur != STATUS_DEBT:
        return STATUS_DEBT
    # обратно в «Оплачено» — только при заполненной «Сумме платежей»: пустое поле даёт остаток +Сумма З (дефект формулы CRM)
    if bal >= -EPS and cur == STATUS_DEBT and total and total > 0 and cu.get(PAID) not in (None, ""):
        return STATUS_PAID
    return None


def log(rec: dict) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def prepare(cl: Any, deal: dict) -> dict:
    """Сделка с «Суммой З» > 0, пустой «Суммой платежей» и без платежей → пишем 0 и перечитываем (формула CRM пересчитается)."""
    a = deal["attributes"]
    cu = a.get("customs") or {}
    total = _num(cu.get(SUM))
    if not total or cu.get(PAID) not in (None, "") or ARCHIVE.match(a.get("name") or ""):
        return deal
    if cl.get(f"deals/{deal['id']}/invoice-payments", per_page=1).get("data"):
        return deal   # платежи есть — сумму посчитает sync_deal_payments, нулём не затираем
    cl.patch(f"deals/{deal['id']}", {"data": {"type": "deals", "id": str(deal["id"]), "attributes": {"customs": {PAID: 0}}}})
    log({"ts": datetime.now().isoformat(timespec="seconds"), "deal": deal["id"], "number": a.get("number"), "zero_paid": True})
    time.sleep(1.5)
    return cl.get(f"deals/{deal['id']}", include="status")["data"]


def apply_one(cl: Any, deal: dict) -> str | None:
    """Решить и записать для одной прочитанной сделки (include=status). Возвращает новый статус или None."""
    deal = prepare(cl, deal)
    want = decide(deal)
    if not want:
        return None
    a = deal["attributes"]
    old = rel_id(deal, "status")
    ok = set_status(cl, deal["id"], want)
    log({"ts": datetime.now().isoformat(timespec="seconds"), "deal": deal["id"], "number": a.get("number"),
         "balance": (a.get("customs") or {}).get(BAL), "old": old, "new": want, "ok": ok})
    return want if ok else None


def check_deal(cl: Any, deal_id: str) -> str | None:
    return apply_one(cl, cl.get(f"deals/{deal_id}", include="status")["data"])


# --- отложенная проверка по вебхуку: один рабочий поток, повторные правки одной сделки сдвигают срок ---
_due: dict[str, float] = {}
_lock = threading.Lock()
_worker: threading.Thread | None = None


def schedule(deal_id: Any, delay: float = DELAY) -> None:
    did = str(deal_id or "").strip()
    if not did.isdigit():
        return
    global _worker
    with _lock:
        _due[did] = time.time() + delay
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_loop, name="debt-status", daemon=True)
            _worker.start()


def _client():
    from app.collector import SynergyClient
    from app.config import Settings
    s = Settings()
    return SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                         min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)


def _loop() -> None:
    cl = None
    idle = 0
    while idle < 120:   # поток засыпает сам после 2 минут без дел, следующий schedule() запустит новый
        now = time.time()
        with _lock:
            ready = [d for d, t in _due.items() if t <= now]
            for d in ready:
                _due.pop(d, None)
        if not ready:
            idle += 1
            time.sleep(1.0)
            continue
        idle = 0
        for did in ready:
            try:
                cl = cl or _client()
                new = check_deal(cl, did)
                if new:
                    logger.info("сделка %s: статус по остатку → %s (после правки)", did, new)
            except Exception:  # noqa: BLE001 — таймер подстрахует
                logger.exception("проверка остатка сделки %s", did)
