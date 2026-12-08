#!/usr/bin/env python3
"""Этап 2 склада данных: деньги (платежи, счета, 1С, финансы сделок) -> PostgreSQL `warehouse`.

Запускается НА ОФИСЕ (там finance.db): читает его только на чтение и печатает SQL-поток
(DDL + TRUNCATE-подобная пересборка + COPY) для `psql -1`. Без зависимостей, чистый python3.
Склад ничего не пишет обратно. Слои: raw — сырой JSON 1С как пришёл; core — типизированные таблицы.
"""
import csv
import io
import json
import sqlite3
import sys

DB = "/home/user/finance/data/finance.db"


def num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def js(v):
    return None if v is None else json.dumps(v, ensure_ascii=False)


def sql_rows(db, q):
    return [tuple(r) for r in db.execute(q)]


def uat(db, kind):
    for key, data in db.execute("SELECT key, data FROM uat_1c WHERE kind=?", (kind,)):
        try:
            yield key, json.loads(data)
        except ValueError:
            continue


def receipts(db):
    for key, d in uat(db, "rcpt"):
        yield (d.get("ref") or key, d.get("number"), d.get("date"), d.get("kind"), num(d.get("amount")), d.get("purpose"),
               d.get("counterparty"), d.get("inn"), d.get("org"), d.get("pp_number"), d.get("pp_date") or None,
               d.get("invoice_number"), d.get("invoice_date") or None, js(d.get("lines")))


def realizations(db):
    n = 0
    for key, docs in uat(db, "real"):
        for d in docs if isinstance(docs, list) else [docs]:
            n += 1
            yield (n, d.get("number") or key, d.get("date") or None, d.get("posted"), num(d.get("amount")), d.get("org"),
                   d.get("cp"), d.get("inn"), d.get("comment"), js(d.get("lines")))


def deal_finance(db):
    for deal_id, number, data in db.execute("SELECT deal_id, number, data FROM uat_deals"):
        try:
            d = json.loads(data)
        except ValueError:
            continue
        yield (deal_id, number, d.get("customer"), d.get("inn_z"), num(d.get("sum_z")), d.get("org_z"), d.get("form_z"),
               num(d.get("sum_i")), d.get("org_i"), d.get("form_i"), num(d.get("hours_z")), num(d.get("rate_z")),
               num(d.get("hours_i")), num(d.get("rate_i")), d.get("start") or None, d.get("end") or None,
               d.get("responsible"), d.get("realiz_no"), d.get("realiz_date") or None, d.get("exec_name"),
               d.get("exec_inn"), num(d.get("paid_sum")), num(d.get("cond_pct")), d.get("stage"))


def raw_1c(db):
    for kind, key, data in db.execute("SELECT kind, key, data FROM uat_1c"):
        yield kind, key, data


TABLES = [
    ("core.payment", """id text PRIMARY KEY, number int, op_at timestamptz, created_at timestamptz, updated_at timestamptz,
        amount numeric, direction text, status text, purpose text, description text, doc1c text, deal_id text,
        deal_number text, deal_name text""",
     lambda db: sql_rows(db, "SELECT id, number, op_at, created_at, updated_at, amount, direction, status, purpose, description, doc1c, deal_id, deal_number, deal_name FROM pay_cache"),
     ["(deal_id)", "(op_at)"]),
    ("core.invoice", """id text PRIMARY KEY, number text, issued date, amount numeric, balance numeric, status text,
        payer_id text, payer_name text, payer_inn text, deal_id text, deal_number text, deal_name text, manager text, purpose text""",
     lambda db: sql_rows(db, "SELECT id, number, issued, amount, balance, status, payer_id, payer_name, payer_inn, deal_id, deal_number, deal_name, manager, purpose FROM inv_cache"),
     ["(payer_inn)", "(deal_id)"]),
    ("core.company", "id text PRIMARY KEY, inn text, kpp text, name text, created timestamptz, archived boolean",
     lambda db: sql_rows(db, "SELECT id, inn, kpp, name, created, archived FROM company_index"), ["(inn)"]),
    ("core.company_balance", "company_id text, org text, amount numeric, inn text, written_at timestamptz, PRIMARY KEY (company_id, org)",
     lambda db: sql_rows(db, "SELECT company_id, org, amount, inn, written_at FROM company_balances"), ["(inn)"]),
    ("core.onec_receipt", """ref text PRIMARY KEY, number text, date timestamp, kind text, amount numeric, purpose text,
        counterparty text, inn text, org text, pp_number text, pp_date timestamp, invoice_number text, invoice_date date, lines jsonb""",
     receipts, ["(inn)", "(date)", "(invoice_number)"]),
    ("core.onec_realization", """id int PRIMARY KEY, number text, date date, posted boolean, amount numeric, org text,
        counterparty text, inn text, comment text, lines jsonb""", realizations, ["(inn)", "(number)"]),
    ("core.deal_finance", """deal_id text PRIMARY KEY, number text, customer text, inn_z text, sum_z numeric, org_z text,
        form_z text, sum_i numeric, org_i text, form_i text, hours_z numeric, rate_z numeric, hours_i numeric, rate_i numeric,
        start date, finish date, responsible text, realiz_no text, realiz_date date, exec_name text, exec_inn text,
        paid_sum numeric, cond_pct numeric, stage text""", deal_finance, ["(inn_z)", "(realiz_no)"]),
    ("raw.onec_uat", "kind text, key text, data jsonb, PRIMARY KEY (kind, key)", raw_1c, []),
]


def main():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    out = sys.stdout
    out.write("SET client_encoding='UTF8';\n")
    for name, ddl, src, idx in TABLES:
        out.write(f"DROP TABLE IF EXISTS {name} CASCADE;\nCREATE TABLE {name} ({ddl});\n")
        for n, cols in enumerate(idx, 1):
            out.write(f"CREATE INDEX {name.split('.')[1]}_i{n} ON {name} {cols};\n")
        rows = list(src(db))
        out.write(f"COPY {name} FROM STDIN WITH (FORMAT csv, NULL '');\n")
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
        out.write(buf.getvalue() + "\\.\n")
        print(f"{name}: {len(rows)}", file=sys.stderr)
    out.write("CREATE TABLE IF NOT EXISTS core.load_log (at timestamptz, note text);\n"
              "INSERT INTO core.load_log VALUES (now(), 'этап 2: деньги и 1С');\n")


if __name__ == "__main__":
    main()
