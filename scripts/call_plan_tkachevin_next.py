#!/usr/bin/env python
"""План Ткачевина на следующий день (03.12.2026): остатки прошлого списка + новые из пула, без пересечений с Кудриным.

    sudo -u claude .venv/bin/python scripts/call_plan_tkachevin_next.py --since 2026-12-02 --size 60 --validate

Остаток = контакты текущего `top.json`, с которыми не было разговора от 20 с после даты --since (недозвоны идут на повтор).
Добавляем из пула до --size: не из списка Кудрина (контакт, номер, компания), без номеров, на которые звонили за 90 дней, с проверкой карточки.
Пишет новый `top.json` (прежний сохраните как top_ГГГГММДД.json вручную). В CRM не пишет: запись — call_plan_day.py --apply --who Ткачевин.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import call_plan_build as cb  # noqa: E402
from call_plan_kudrin_build import d10, recently_called  # noqa: E402

DATA = ROOT / "data" / "call_plan"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--size", type=int, default=60)
    ap.add_argument("--validate", action="store_true")
    a = ap.parse_args()
    top = json.loads((DATA / "top.json").read_text(encoding="utf-8"))
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    talked = {d10(r[0]) for r in conn.execute("SELECT client_phone FROM calls WHERE vats_login='ткачевин' AND local_date>=? AND duration_sec>=20", (a.since,))}
    keep = [r for r in top if d10(r["phone"]) not in talked]
    print(f"прежний список {len(top)}; был разговор: {len(top) - len(keep)}; остаётся на повтор: {len(keep)}")
    kud = json.loads((DATA / "kudrin" / "top.json").read_text(encoding="utf-8"))
    k_contacts, k_phones, k_comps = ({str(r[k]) for r in kud} for k in ("contact_id",)), {d10(r["phone"]) for r in kud}, {str(r["company_id"]) for r in kud}
    k_contacts = {str(r["contact_id"]) for r in kud}
    used = {str(r["contact_id"]) for f in DATA.glob("top*.json") for r in json.loads(f.read_text(encoding="utf-8"))}      # любой его прежний список
    keep_phones, keep_comps = {d10(r["phone"]) for r in keep}, {str(r["company_id"]) for r in keep}
    called = recently_called()
    pool = json.loads((DATA / "pool.json").read_text(encoding="utf-8"))["pool"]
    free = [r for r in pool if str(r["contact_id"]) not in used | k_contacts and d10(r["phone"]) not in called | k_phones | keep_phones
            and str(r["company_id"]) not in k_comps | keep_comps]
    need = max(0, a.size - len(keep))
    quota = [round(need * 0.5), round(need / 3), need - round(need * 0.5) - round(need / 3)]
    new = cb.select_top(free, quota, 2, cb.make_validator() if a.validate else None) if need else []
    out = keep + new
    (DATA / "top.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"новых из пула: {len(new)}; всего в плане: {len(out)}; пересечений с Кудриным: "
          f"{sum(1 for r in out if str(r['contact_id']) in k_contacts or d10(r['phone']) in k_phones or str(r['company_id']) in k_comps)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
