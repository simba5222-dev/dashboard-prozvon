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
    out.write("SET client_encoding='UTF8';\n")
    for name, ddl, rows in [
        ("core.ad_call", """callid text PRIMARY KEY, started_at timestamptz, phone10 text, line10 text, channel text, grp text,
            manager text, duration_sec int, status text, contact_id text""", call_rows),
        ("core.ad_order", """order_id text PRIMARY KEY, contact_id text, phone10 text, number int, created_at timestamptz,
            stage text, kind text, source text, company_id text, deal_ids text""", order_rows)]:
        out.write(f"DROP TABLE IF EXISTS {name} CASCADE;\nCREATE TABLE {name} ({ddl});\nCOPY {name} FROM STDIN WITH (FORMAT csv, NULL '');\n")
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
        out.write(buf.getvalue() + "\\.\n")
        print(f"{name}: {len(rows)}", file=sys.stderr)


if __name__ == "__main__":
    main()
