#!/usr/bin/env python
"""План Кудрина на следующий день: остатки прошлого списка + новые из пула, без пересечений с Ткачевиным.

    sudo -u claude .venv/bin/python scripts/call_plan_kudrin_next.py --since 2026-12-04 --date 2026-12-07 --size 60 --validate

Зеркало call_plan_tkachevin_next.py. Остаток = контакты `kudrin/top.json`, с которыми не было разговора от 20 с после --since
(недозвоны идут на повтор). Новые из пула — не из списков Ткачевина (контакт, номер, компания), не из прежних списков Кудрина,
без номеров, на которые звонили за 90 дней, с проверкой живой карточки. Прежний top.json сохраняется как top_prev.json.
В CRM не пишет: запись — call_plan_day.py --apply --who Кудрин --dir kudrin.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import call_plan_build as cb  # noqa: E402
from call_plan_kudrin_build import d10, recently_called, tkachevin_sets  # noqa: E402

DATA = ROOT / "data" / "call_plan"
OUT = DATA / "kudrin"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--date", help="на какой день (ГГГГ-ММ-ДД), по умолчанию завтра")
    ap.add_argument("--size", type=int, default=60)
    ap.add_argument("--validate", action="store_true")
    a = ap.parse_args()
    top = json.loads((OUT / "top.json").read_text(encoding="utf-8"))
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    talked = {d10(r[0]) for r in conn.execute(
        "SELECT client_phone FROM calls WHERE vats_login='кудрин' AND local_date>=? AND duration_sec>=20", (a.since,))}
    keep = [r for r in top if d10(r["phone"]) not in talked]
    print(f"прежний список {len(top)}; был разговор: {len(top) - len(keep)}; остаётся на повтор: {len(keep)}")
    t_contacts, t_phones, t_comps = tkachevin_sets()
    used = {str(r["contact_id"]) for f in OUT.glob("top*.json") for r in json.loads(f.read_text(encoding="utf-8"))}
    keep_phones, keep_comps = {d10(r["phone"]) for r in keep}, {str(r["company_id"]) for r in keep}
    called = recently_called()
    pool = json.loads((DATA / "pool.json").read_text(encoding="utf-8"))["pool"]
    free = [r for r in pool if str(r["contact_id"]) not in used | t_contacts
            and d10(r["phone"]) not in called | t_phones | keep_phones
            and str(r["company_id"]) not in t_comps | keep_comps]
    need = max(0, a.size - len(keep))
    quota = [round(need * 0.5), round(need / 3), need - round(need * 0.5) - round(need / 3)]
    new = cb.select_top(free, quota, 2, cb.make_validator() if a.validate else None) if need else []
    out = keep + new
    day = date.fromisoformat(a.date) if a.date else date.today() + timedelta(days=1)
    shutil.copyfile(OUT / "top.json", OUT / "top_prev.json")   # copyfile, не copy: copy меняет права, а файл мог создать другой пользователь (09.12 это уронило план Кудрина)
    (OUT / "top.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    (OUT / f"top_{day:%Y%m%d}.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"новых из пула: {len(new)}; всего в плане на {day:%d.%m}: {len(out)}; пересечений с Ткачевиным: "
          f"{sum(1 for r in out if str(r['contact_id']) in t_contacts or d10(r['phone']) in t_phones or str(r['company_id']) in t_comps)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
