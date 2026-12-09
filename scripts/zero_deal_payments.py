#!/usr/bin/env python
"""«Сумма платежей» (custom-30778) = 0 у сделок без платежей, где поле пустое, а «Сумма З» (custom-11983) не нулевая.

Зачем: «Остаток руб З» (custom-12012) в Synergy = «Сумма платежей» − «Сумма З». Если «Сумма платежей» ПУСТА, формула не берёт
её за ноль, а выдаёт +Сумма З (должно быть −Сумма З). Найдено 09.12.2026 на сделке №67030. Таймер sync_deal_payments пустое
поле при нулевой сумме не пишет, поэтому сделки без платежей оставались с обратным знаком остатка.

    .venv/bin/python scripts/zero_deal_payments.py                    показать (все сделки, без записи)
    .venv/bin/python scripts/zero_deal_payments.py --apply            записать
    .venv/bin/python scripts/zero_deal_payments.py --deal 3644420 --apply   одна сделка (id в Synergy)
    .venv/bin/python scripts/zero_deal_payments.py --recent 3 --apply       только 3 последние страницы по дате правки (для таймера)

Пишет ТОЛЬКО 0 и ТОЛЬКО в пустое поле; сделки, у которых есть платежи, не трогает (их считает sync_deal_payments).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.collector import SynergyClient  # noqa: E402
from app.config import Settings  # noqa: E402

PAID, SUM = "custom-30778", "custom-11983"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def deals_with_payments(cl) -> set[str]:
    seen, page = set(), 1
    while True:
        d = cl.get("invoice-payments", per_page=50, include="deal", **{"page[number]": page})   # без include связь со сделкой не отдаётся
        for r in d["data"]:
            x = (r["relationships"].get("deal") or {}).get("data")
            if x:
                seen.add(str(x["id"]))
        if len(d["data"]) < 50:
            if not seen:
                raise SystemExit("платежи прочитаны, но ни одной связи со сделкой — остановка, чтобы не писать нули вслепую")
            return seen
        page += 1


def candidates(deal: dict) -> bool:
    cu = deal["attributes"].get("customs") or {}
    s = _num(cu.get(SUM))
    return cu.get(PAID) in (None, "") and bool(s)


def write_zero(cl, did: str) -> bool:
    """Нуль пишем только если у самой сделки платежей нет (страховка от неполного общего списка платежей)."""
    if (cl.get(f"deals/{did}/invoice-payments", per_page=1).get("data") or []):
        return False
    cl.patch(f"deals/{did}", {"data": {"type": "deals", "id": str(did), "attributes": {"customs": {PAID: 0}}}})
    return True


def run(cl, apply: bool, recent: int = 0, one: str = "") -> int:
    if one:
        d = cl.get(f"deals/{one}")["data"]
        targets = [d] if candidates(d) else []
    else:
        paid = deals_with_payments(cl)
        print(f"сделок с платежами (не трогаем): {len(paid)}", flush=True)
        targets, page = [], 1
        while True:
            sort = "-updated-at" if recent else "-created-at"
            d = cl.get("deals", per_page=50, sort=sort, **{"page[number]": page})
            targets += [x for x in d["data"] if str(x["id"]) not in paid and candidates(x)]
            if len(d["data"]) < 50 or (recent and page >= recent):
                break
            page += 1
            if page % 100 == 0:
                print(f"  прочитано страниц {page}, подходит {len(targets)}", flush=True)
    print(f"подходит сделок: {len(targets)}" + ("" if apply else " (показ, без записи)"), flush=True)
    done = failed = skipped = 0
    for x in targets:
        a = x["attributes"]
        if not apply:
            if done < 10:
                print(f"  сделка №{a.get('number')} (id {x['id']}): Сумма З {(a.get('customs') or {}).get(SUM)}, остаток сейчас {(a.get('customs') or {}).get('custom-12012')}")
            done += 1
            continue
        try:
            if write_zero(cl, x["id"]):
                done += 1
            else:
                skipped += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ОШИБКА сделка №{a.get('number')} id {x['id']}: {exc}", flush=True)
        if done % 100 == 0 and done:
            print(f"  записано {done}", flush=True)
    print(f"итог: {'записано' if apply else 'было бы записано'} {done}, пропущено (платежи есть) {skipped}, ошибок {failed}", flush=True)
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--deal", default="")
    ap.add_argument("--recent", type=int, default=0, help="только N последних страниц по дате правки")
    args = ap.parse_args()
    s = Settings()
    cl = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=60.0,
                       min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)
    t = time.time()
    rc = run(cl, args.apply, args.recent, args.deal)
    print(f"время {time.time() - t:.0f} с")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
