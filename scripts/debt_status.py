#!/usr/bin/env python
"""Контроль «Остаток руб З» (custom-12012) → статус сделки (решение владельца 09.12.2026).

  остаток < 0 при любом статусе, кроме «ДОЛГ !!!» → «ДОЛГ !!!» (4173), даже если оплаты не было
  статус «ДОЛГ !!!» и остаток ≥ 0 («Сумма З» > 0, «Сумма платежей» заполнена) → «Оплачено» (4130)
Сделке без платежей с пустой «Суммой платежей» при записи сначала ставится 0 (иначе CRM показывает остаток с плюсом).
Подробности — app/debt_status.py.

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
from app.debt_status import BAL, PAID, SUM, apply_one, decide, log  # noqa: E402,F401
from app.period_close import STATUS_DEBT, STATUS_PAID, rel_id, set_status  # noqa: E402,F401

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
            if not apply:   # показ: без записи нуля, остаток у сделок с пустой «Суммой платежей» ещё с обратным знаком
                want = decide(x)
                if want:
                    n_debt += want == STATUS_DEBT
                    n_paid += want == STATUS_PAID
                    if n_debt + n_paid <= 10:
                        print(f"  №{x['attributes'].get('number')} id {x['id']}: остаток {(x['attributes'].get('customs') or {}).get(BAL)}, статус {rel_id(x, 'status')} → {want}")
                continue
            try:
                want = apply_one(cl, x)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"  ОШИБКА сделка №{x['attributes'].get('number')} id {x['id']}: {exc}", flush=True)
                continue
            if want:
                n_debt += want == STATUS_DEBT
                n_paid += want == STATUS_PAID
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
