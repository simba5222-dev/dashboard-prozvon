#!/usr/bin/env python
"""Склад: рекламные звонки (поток 1) и цепочка звонок -> заявка -> сделка. Печатает SQL-поток для `psql -1` (как warehouse_load.py).

Источники: data/warehouse/ad_calls_office.json (звонки с офиса) и data/warehouse/ad_funnel.json (скрипт ad_funnel.py).
Канал рекламы — по номеру, на который позвонили (`diversion`), имя берём из `lines` дашборда.
"""
import csv
import io
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def rub(v):
    """Авито отдаёт расходы по объявлениям в копейках; бонусы Авито (allSpending − spending) в расход не входят."""
    return None if v is None else round(v / 100.0, 2)


def p10(v):
    return re.sub(r"\D", "", v or "")[-10:]


def main(out=sys.stdout):
    calls = json.loads((ROOT / "data/warehouse/ad_calls_office.json").read_text(encoding="utf-8"))
    fun = json.loads((ROOT / "data/warehouse/ad_funnel.json").read_text(encoding="utf-8"))["contacts"]
    db = sqlite3.connect(f"file:{ROOT / 'data/dashboard.db'}?mode=ro", uri=True, timeout=30)
    names = {r[0]: r[1] for r in db.execute("SELECT phone10, name FROM lines")}
    call_rows, order_rows = [], []
    for c in calls:
        ph, line = p10(c["phone"]), p10(c.get("diversion"))
        f = fun.get(ph) or {}
        call_rows.append((c["callid"], c["start"], ph, line, names.get(line) or "", c.get("group"), c.get("user"),
                          c.get("duration") or 0, c.get("status"), f.get("contact_id") or ""))
    for ph, f in fun.items():
        for o in f.get("orders") or []:
            order_rows.append((o["id"], f.get("contact_id"), ph, o.get("number"), o.get("created"), o.get("stage"), o.get("kind"),
                               o.get("source"), o.get("company_id"), ",".join(o.get("deal_ids") or [])))
    av_calls = [(r[0], r[1], p10(r[2]), str(r[3] or ""), r[4] or 0) for r in db.execute(
        "SELECT call_id, call_time, buyer_phone, item_id, talk_sec FROM avito_calls")]
    titles = {}
    for r in db.execute("SELECT item_id, item_title FROM avito_chats WHERE item_title <> ''"):
        titles[str(r[0])] = r[1]
    try:
        for it in json.loads((ROOT / "data/avito/items.json").read_text(encoding="utf-8")):
            if it.get("title"):
                titles.setdefault(str(it.get("id")), it["title"])
    except (OSError, ValueError):
        pass
    av_items = [(i, ti) for i, ti in titles.items()]
    spend, acc = [], []
    try:
        for month, items in json.loads((ROOT / "data/avito/stats_by_month.json").read_text(encoding="utf-8")).items():
            for iid, m in items.items():
                spend.append((iid, month, m.get("impressions"), m.get("views"), m.get("contacts"), m.get("contactsShowPhone"),
                              m.get("contactsMessenger"), m.get("favorites"), rub(m.get("spending")), rub(m.get("presenceSpending")),
                              rub(m.get("promoSpending"))))
        for g in json.loads((ROOT / "data/avito/spend_month.json").read_text(encoding="utf-8"))["result"]["groupings"]:
            for sp in g.get("spendings") or []:
                acc.append((g["date"][:7], sp.get("slug"), sp.get("value")))
    except (OSError, ValueError, KeyError):
        pass
    out.write("SET client_encoding='UTF8';\n")
    for name, ddl, rows in [
        ("core.ad_call", """callid text PRIMARY KEY, started_at timestamptz, phone10 text, line10 text, channel text, grp text,
            manager text, duration_sec int, status text, contact_id text""", call_rows),
        ("core.ad_order", """order_id text PRIMARY KEY, contact_id text, phone10 text, number int, created_at timestamptz,
            stage text, kind text, source text, company_id text, deal_ids text""", order_rows),
        ("core.avito_call", "call_id text PRIMARY KEY, call_time timestamptz, buyer10 text, item_id text, talk_sec int", av_calls),
        ("core.avito_item", "item_id text PRIMARY KEY, title text", av_items),
        ("core.avito_spend", """item_id text, month text, impressions int, views int, contacts int, contacts_phone int,
            contacts_chat int, favorites int, spend numeric, spend_presence numeric, spend_promo numeric, PRIMARY KEY (item_id, month)""", spend),
        ("core.avito_account_spend", "month text, kind text, value numeric, PRIMARY KEY (month, kind)", acc)]:
        out.write(f"DROP TABLE IF EXISTS {name} CASCADE;\nCREATE TABLE {name} ({ddl});\nCOPY {name} FROM STDIN WITH (FORMAT csv, NULL '');\n")
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
        out.write(buf.getvalue() + "\\.\n")
        print(f"{name}: {len(rows)}", file=sys.stderr)


if __name__ == "__main__":
    main()
