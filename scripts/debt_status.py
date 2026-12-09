#!/usr/bin/env python
"""Контроль «Остаток руб З» (custom-12012) → статус сделки (решение владельца 09.12.2026).

  статус «Оплачено» и остаток < 0            → «ДОЛГ !!!» (4173)
  статус «ДОЛГ !!!» и остаток ≥ 0 («Сумма З» > 0, «Сумма платежей» заполнена) → «Оплачено» (4130)
«Счет выставлен» (ждём оплату) и пустой статус не трогаем: отрицательный остаток там просто «платежа ещё нет».

Исключение: архивные сделки из 1С (название «1С … стр.») не трогаем — платежи по ним в Synergy не привязаны,
остаток отрицательный только из-за этого.

    .venv/bin/python scripts/debt_status.py                       показать (все сделки, без записи)
    .venv/bin/python scripts/debt_status.py --apply --recent 3    записать по 3 последним страницам (по дате правки) — режим таймера
    .venv/bin/python scripts/debt_status.py --apply --limit 20    первые 20 подходящих (пробный запуск)
    .venv/bin/python scripts/debt_status.py --deal 3644420 --apply

Каждое изменение пишется в data/debt_status_log.jsonl вместе с прежним статусом — по нему можно откатить.
Остаток читаем из CRM как есть (формулу не пересчитываем): сначала должна быть проставлена «Сумма платежей»
(scripts/zero_deal_payments.py), иначе остаток у сделок без платежей показывается с обратным знаком.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.collector import SynergyClient  # noqa: E402
from app.config import Settings  # noqa: E402
from app.period_close import STATUS_DEBT, STATUS_PAID, rel_id, set_status  # noqa: E402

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
    # Алгоритм владельца (09.12.2026): счёт выставлен → платёж разнесён: «Оплачено» → остаток стал отрицательным: «ДОЛГ !!!».
    # Поэтому в ДОЛГ переводим только из «Оплачено»; «Счет выставлен» (ждём оплату) и пустой статус не трогаем.
    if bal < -EPS and cur == STATUS_PAID:
        return STATUS_DEBT
    # обратно в «Оплачено» — только при заполненной «Сумме платежей»: пустое поле даёт остаток +Сумма З (дефект формулы CRM)
    if bal >= -EPS and cur == STATUS_DEBT and total and total > 0 and cu.get(PAID) not in (None, ""):
        return STATUS_PAID
    return None


def log(rec: dict) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def run(cl, apply: bool, recent: int, limit: int, one: str) -> int:
    if one:
        batches = [[cl.get(f"deals/{one}", include="status")["data"]]]
    else:
        def pages():
            page = 1
            while True:
                d = cl.get("deals", per_page=50, include="status", sort="-updated-at" if recent else "-created-at", **{"page[number]": page})
                yield d["data"]
                if len(d["data"]) < 50 or (recent and page >= recent):
                    return
                page += 1
                if page % 100 == 0:
                    print(f"  прочитано страниц {page}", flush=True)
        batches = pages()
    n_debt = n_paid = failed = 0
    for batch in batches:
        for x in batch:
            want = decide(x)
            if not want:
                continue
            a = x["attributes"]
            bal = (a.get("customs") or {}).get(BAL)
            old = rel_id(x, "status")
            if want == STATUS_DEBT:
                n_debt += 1
            else:
                n_paid += 1
            if not apply:
                if n_debt + n_paid <= 10:
                    print(f"  №{a.get('number')} id {x['id']}: остаток {bal}, статус {old} → {want}")
                continue
            ok = set_status(cl, x["id"], want)
            log({"ts": datetime.now().isoformat(timespec="seconds"), "deal": x["id"], "number": a.get("number"), "balance": bal, "old": old, "new": want, "ok": ok})
            if not ok:
                failed += 1
            if (n_debt + n_paid) % 100 == 0:
                print(f"  обработано {n_debt + n_paid}", flush=True)
            if limit and n_debt + n_paid >= limit:
                break
        if limit and n_debt + n_paid >= limit:
            break
    print(f"итог: {'записано' if apply else 'было бы записано'} — в ДОЛГ {n_debt}, в «Оплачено» {n_paid}, не удалось {failed}", flush=True)
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--recent", type=int, default=0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--deal", default="")
    args = ap.parse_args()
    s = Settings()
    cl = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=60.0,
                       min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)
    t = time.time()
    rc = run(cl, args.apply, args.recent, args.limit, args.deal)
    print(f"время {time.time() - t:.0f} с")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
