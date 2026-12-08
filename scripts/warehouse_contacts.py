#!/usr/bin/env python
"""Кэш «контакт -> компании» для склада данных (только чтение Synergy).

Берёт контакты, которые встречаются в наших номерах/звонках (`numbers.contact_id`), пачками по 50 с
`include=companies`. Повторно запрашивает только новые контакты (и раз в неделю — те, у кого компании не было).
Результат: data/warehouse/contact_company.json  {contact_id: [company_id, ...]}.
"""
import json
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402

CACHE = ROOT / "data/warehouse/contact_company.json"


def main() -> None:
    s = get_settings()
    cl = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=60.0)
    db = sqlite3.connect(f"file:{ROOT / 'data/dashboard.db'}?mode=ro", uri=True, timeout=30)
    ids = [r[0] for r in db.execute("SELECT DISTINCT contact_id FROM numbers WHERE contact_id <> ''")]
    try:
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {"seen": {}, "map": {}}
    seen, mp = cache["seen"], cache["map"]
    retry_empty = date.today().weekday() == 0          # по понедельникам перепроверяем контакты без компании
    todo = [i for i in ids if i not in seen or (retry_empty and not mp.get(i) and seen[i] != date.today().isoformat())]
    print(f"контактов {len(ids)}, к запросу {len(todo)}", flush=True)
    for k in range(0, len(todo), 50):
        part = todo[k:k + 50]
        q = cl.get("contacts", per_page=50, include="companies", **{"filter[id]": ",".join(part)})
        for d in q.get("data") or []:
            rel = ((d.get("relationships") or {}).get("companies") or {}).get("data") or []
            mp[str(d["id"])] = [str(r["id"]) for r in rel]
            seen[str(d["id"])] = date.today().isoformat()
        for i in part:                                  # контакта нет в ответе — удалён/недоступен: помечаем, чтобы не гонять заново
            seen.setdefault(i, date.today().isoformat())
        if (k // 50) % 20 == 19:
            CACHE.parent.mkdir(exist_ok=True)
            CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            print(f"  {k + 50}/{len(todo)}", flush=True)
        time.sleep(0.25)
    CACHE.parent.mkdir(exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CACHE)
    print(f"готово: контактов в кэше {len(seen)}, с компанией {sum(1 for v in mp.values() if v)}", flush=True)


if __name__ == "__main__":
    main()
