#!/usr/bin/env python
"""Этап 1 склада данных: звонки, менеджеры, номера, заявки, сделки -> PostgreSQL `warehouse` (схема core).

Читает локальные источники (только чтение) и печатает в stdout SQL-поток: DDL, затем по каждой
таблице TRUNCATE + COPY ... FROM STDIN. Всё в одной транзакции (запускать psql с -1): либо склад
обновился целиком, либо не изменился. Отправка на офис — `scripts/warehouse_load.sh`.
Склад ничего не пишет обратно в источники. Секретов в потоке нет (ссылки на записи не грузим).
"""
import csv
import io
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (таблица, DDL колонок, SELECT из sqlite | None, индексы)
TABLES = [
    ("core.manager", """vats_login text PRIMARY KEY, display_name text, synergy_user text, dept text, active boolean,
        is_demo boolean, vats_user text, phone text, ext text""",
     "SELECT vats_login, display_name, synergy_user, dept, active, is_demo, vats_user, phone, ext FROM managers", []),
    ("core.line", """phone10 text PRIMARY KEY, name text, kind text, is_general boolean, in_scope boolean, owner_name text,
        channel text""",
     "SELECT phone10, name, kind, is_general, in_scope, owner_name, NULL FROM lines", []),
    ("core.number", "phone10 text PRIMARY KEY, name text, contact_id text, category text, cards int, orders int",
     "SELECT phone10, name, contact_id, category, cards, orders FROM numbers", []),
    ("core.call", """uid text PRIMARY KEY, vats_login text, client_phone text, direction text, status text,
        started_at timestamptz, local_date date, wait_sec int, duration_sec int, in_group boolean, diversion text,
        is_demo smallint, has_record boolean""",
     """SELECT uid, vats_login, client_phone, direction, status, started_at, local_date, wait_sec, duration_sec,
               in_group, diversion, is_demo, (record_url IS NOT NULL AND record_url <> '') FROM calls""",
     ["(local_date)", "(vats_login, local_date)", "(client_phone)"]),
    ("core.call_order", """order_id text, call_uid text, name text, created_at timestamptz, responsible text,
        stage_name text, stage_kind text, amount numeric, is_demo smallint, PRIMARY KEY (order_id, call_uid)""",
     "SELECT order_id, call_uid, name, created_at, responsible, stage_name, stage_kind, amount, is_demo FROM call_orders",
     ["(call_uid)"]),
    ("core.order", """order_id text PRIMARY KEY, number text, responsible_id text, equipment text, stage_kind text,
        created_at timestamptz, updated_at timestamptz""",
     "SELECT order_id, number, responsible_id, equipment, stage_kind, created_at, updated_at FROM order_index", []),
    ("core.call_order_link", """call_uid text, order_id text, source text, confidence text, written_at timestamptz,
        PRIMARY KEY (call_uid, order_id)""",
     "SELECT call_uid, order_id, source, confidence, written_at FROM call_order_links", ["(order_id)"]),
    ("core.company_merge", "dup_id text PRIMARY KEY, master_id text, inn text, merged_at timestamptz",
     "SELECT dup_id, master_id, inn, merged_at FROM company_merges", ["(master_id)"]),
    ("core.contact_company", "contact_id text, company_id text, PRIMARY KEY (contact_id, company_id)", "@contacts", ["(company_id)"]),
    ("core.deal", """id text PRIMARY KEY, number int, created date, company_id text, contact_id text, stage text,
        kind text, sum_z numeric, sum_i numeric""", None, ["(company_id)", "(created)"]),
]


def emit(rows, out):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    out.write(buf.getvalue())


def main(out=sys.stdout) -> None:
    db = sqlite3.connect(f"file:{ROOT / 'data/dashboard.db'}?mode=ro", uri=True, timeout=30)
    out.write("SET client_encoding='UTF8';\n")
    for name, ddl, sel, idx in TABLES:
        out.write(f"DROP TABLE IF EXISTS {name} CASCADE;\nCREATE TABLE {name} ({ddl});\n")
        for n, cols in enumerate(idx, 1):
            out.write(f"CREATE INDEX {name.split('.')[1]}_i{n} ON {name} {cols};\n")
        if sel == "@contacts":
            try:
                mp = json.loads((ROOT / "data/warehouse/contact_company.json").read_text(encoding="utf-8"))["map"]
            except (OSError, ValueError, KeyError):
                mp = {}
            rows = [(cid, co) for cid, cos in mp.items() for co in cos]
        elif sel is None:
            try:
                deals = json.loads((ROOT / "data/motivation/deals_new.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                deals = []
            rows = [(d["id"], d.get("number"), d.get("created"), d.get("company_id"), d.get("contact_id"),
                     d.get("stage"), d.get("kind"), d.get("sum_z"), d.get("sum_i")) for d in deals]
        else:
            rows = db.execute(sel).fetchall()
        out.write(f"COPY {name} FROM STDIN WITH (FORMAT csv, NULL '');\n")
        emit(rows, out)
        out.write("\\.\n")
        print(f"{name}: {len(rows)}", file=sys.stderr)
    out.write("CREATE TABLE IF NOT EXISTS core.load_log (at timestamptz, note text);\n"
              "INSERT INTO core.load_log VALUES (now(), 'этап 1: полная перезагрузка');\n")


if __name__ == "__main__":
    main()
