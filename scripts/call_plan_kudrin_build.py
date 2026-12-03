#!/usr/bin/env python
"""Список контактов для прозвона Кудрина Ивана (03.12.2026) по тем же правилам, что у Ткачевина, но НЕ ПЕРЕСЕКАЮЩИЙСЯ с ним.

    sudo -u claude .venv/bin/python scripts/call_plan_kudrin_build.py --date 2026-12-04 [--size 60] [--validate]

Берём пул `data/call_plan/pool.json` («работали, не звонили 3+ мес», ABC по компаниям) и убираем:
  * всё, что есть в планах Ткачевина (`top*.json`, `day_plan_*.json`, его текущий список): по контакту, по номеру и по КОМПАНИИ целиком
    (два менеджера не звонят одной компании);
  * любые номера, на которые звонили за последние 90 дней (по нашей базе: звонки Ткачевина «мимо плана» тоже);
  * контакты, ушедшие в `exclude.json`, и тех, кто не прошёл проверку живой карточки в Synergy (архив, «мусор», исполнитель, «не звонить»).
Результат — `data/call_plan/kudrin/top.json`; в CRM скрипт НИЧЕГО не пишет.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
DATA = ROOT / "data" / "call_plan"
OUT = DATA / "kudrin"


def d10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def tkachevin_sets() -> tuple[set[str], set[str], set[str]]:
    """Контакты, номера и компании, занятые Ткачевиным: все его списки и планы дней."""
    contacts: set[str] = set()
    phones: set[str] = set()
    companies: set[str] = set()
    for f in list(DATA.glob("top*.json")) + list(DATA.glob("day_plan_*.json")):
        try:
            rows = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for r in rows if isinstance(rows, list) else []:
            if r.get("contact_id"):
                contacts.add(str(r["contact_id"]))
            if r.get("phone"):
                phones.add(d10(r["phone"]))
            if r.get("company_id"):
                companies.add(str(r["company_id"]))
    return contacts, phones, companies


def recently_called(days: int = 90) -> set[str]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    try:
        return {d10(r[0]) for r in conn.execute("SELECT DISTINCT client_phone FROM calls WHERE client_phone IS NOT NULL AND local_date >= ?", (since,))}
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="на какой день (ГГГГ-ММ-ДД), по умолчанию завтра")
    ap.add_argument("--size", type=int, default=60)
    ap.add_argument("--validate", action="store_true", help="проверять кандидатов по живой карточке Synergy (читает карточки, ничего не пишет)")
    a = ap.parse_args()
    import call_plan_build as cb
    pool = json.loads((DATA / "pool.json").read_text(encoding="utf-8"))["pool"]
    t_contacts, t_phones, t_companies = tkachevin_sets()
    called = recently_called()
    free = [r for r in pool
            if str(r["contact_id"]) not in t_contacts and d10(r["phone"]) not in t_phones and str(r["company_id"]) not in t_companies
            and d10(r["phone"]) not in called]
    print(f"пул {len(pool)}; у Ткачевина занято: контактов {len(t_contacts)}, компаний {len(t_companies)}; "
          f"звонили за 90 дней: {len(called)} номеров; свободных кандидатов {len(free)}")
    size = a.size
    quota = [round(size * 0.5), round(size * 1 / 3), size - round(size * 0.5) - round(size * 1 / 3)]   # A,B,C как у Ткачевина: 30/20/10 из 60
    top = cb.select_top(free, quota, 2, cb.make_validator() if a.validate else None)
    day = date.fromisoformat(a.date) if a.date else date.today() + timedelta(days=1)
    OUT.mkdir(exist_ok=True)
    (OUT / "top.json").write_text(json.dumps(top, ensure_ascii=False), encoding="utf-8")
    (OUT / f"top_{day:%Y%m%d}.json").write_text(json.dumps(top, ensure_ascii=False), encoding="utf-8")
    from collections import Counter
    cats = Counter(r["abc"] for r in top)
    print(f"в списке на {day:%d.%m.%Y}: {len(top)} контактов (A {cats['A']}, B {cats['B']}, C {cats['C']}), компаний {len({r['company_id'] for r in top})}")
    overlap = [r for r in top if str(r["contact_id"]) in t_contacts or d10(r["phone"]) in t_phones or str(r["company_id"]) in t_companies]
    print("пересечений с Ткачевиным:", len(overlap))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
