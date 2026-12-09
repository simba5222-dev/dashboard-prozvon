#!/usr/bin/env python
"""Разведка (09.12.2026): можно ли привязывать счета 1С к сделкам БЕЗ запроса менеджера — по самим сделкам Synergy.

ТОЛЬКО ЧТЕНИЕ: в CRM и в базу ничего не пишет, сообщений не шлёт. Печатает таблицу и итоги.
Для каждого непривязанного неоплаченного счёта: сделки компаний с тем же ИНН; совпадение =
  сумма счёта = «Сумма З» сделки (±0,5 ₽)  И  адрес объекта сделки есть в строках счёта  И  дата работ в счёте = начало работ сделки
  (или внутри периода сделки). Однозначно (один счёт ↔ одна сделка) — «МОЖНО»; иначе показываем, что именно не сошлось.

    scripts/invoice_autobind_deals.py --since 2026-11-15 [--limit 60]
"""
from __future__ import annotations

import argparse
import collections
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import invoice_autobind as ab  # noqa: E402
from app import payments_ui as pu  # noqa: E402
from app.config import Settings  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-15")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    s = Settings()
    conn = pu._db(s)
    conn.row_factory = sqlite3.Row
    cl = pu._client(s)
    invs = conn.execute("SELECT * FROM inv_cache WHERE deal_id IS NULL AND status != 'paid' AND issued >= ? ORDER BY issued DESC", (a.since,)).fetchall()
    if a.limit:
        invs = invs[:a.limit]
    taken = {r[0] for r in conn.execute("SELECT deal_id FROM inv_cache WHERE deal_id IS NOT NULL AND status != 'paid'")}
    print(f"счетов без сделки с {a.since}: {len(invs)}", flush=True)
    deals_by_inn: dict[str, list[dict]] = {}
    res = []
    t0 = time.time()
    for n, i in enumerate(invs, 1):
        inn = "".join(ch for ch in str(i["payer_inn"] or "") if ch.isdigit())
        if inn not in deals_by_inn:
            out, seen = [], set()
            try:
                for c in pu._companies_by_inn(cl, inn)[:6]:
                    for d in pu._company_deals(cl, c["id"], set(), frozenset(), limit=50):
                        if d["id"] not in seen:
                            seen.add(d["id"])
                            out.append(d)
            except Exception as e:  # noqa: BLE001
                print("  ошибка по ИНН", inn, str(e)[:100], flush=True)
            deals_by_inn[inn] = out
        text = ab._invoice_text(conn, i["number"])
        amount = float(i["amount"] or 0)
        cands = []
        for d in deals_by_inn[inn]:
            miss = []
            if abs((d.get("total") or 0) - amount) >= ab.SUM_EPS and abs((d.get("inv_sum") or 0) - amount) >= ab.SUM_EPS:
                miss.append("сумма")
            start = date.fromisoformat(d["start"]) if d.get("start") else None
            end = date.fromisoformat(d["end"]) if d.get("end") else None
            ds = ab._dates(text)
            if not ds:
                miss.append("в счёте нет даты")
            elif start and not any(start <= x <= (end or start) for x in ds):
                miss.append("дата")
            elif not start:
                miss.append("у сделки нет даты начала")
            if ab.check_address(d.get("address") or "", text):
                miss.append("адрес")
            cands.append((len(miss), miss, d))
        cands.sort(key=lambda x: x[0])
        full = [c for c in cands if c[0] == 0 and c[2]["id"] not in taken]
        res.append((i, full, cands[:2]))
        if n % 20 == 0:
            print(f"  … {n}/{len(invs)}  ({int(time.time() - t0)} с)", flush=True)
    cnt = collections.Counter()
    claimed = collections.Counter(c[2]["id"] for _, full, _ in res for c in full)
    print("\n=== РЕЗУЛЬТАТ (в CRM ничего не записано) ===")
    for i, full, near in res:
        head = f"{i['number']} {i['issued']} {float(i['amount']):>10,.0f} ₽ {str(i['payer_name'] or '')[:28]}".replace(",", " ")
        if len(full) == 1 and claimed[full[0][2]["id"]] == 1:
            d = full[0][2]; cnt["МОЖНО"] += 1
            print(f"МОЖНО  {head} → сделка №{d['number']} «{(d['name'] or '')[:30]}» {d['start']} {d['address'][:35]}")
        elif full:
            cnt["несколько"] += 1
            print(f"НЕСК.  {head} → подходит несколько: " + ", ".join(f"№{c[2]['number']}" for c in full))
        elif near and near[0][0] <= 1 and near[0][2]:
            cnt["почти: " + "+".join(near[0][1])] += 1
            d = near[0][2]
            print(f"ПОЧТИ  {head} → №{d['number']} не сошлось: {', '.join(near[0][1])}")
        else:
            cnt["нет подходящей сделки"] += 1
    print("\nИТОГО:", dict(cnt), "из", len(invs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
