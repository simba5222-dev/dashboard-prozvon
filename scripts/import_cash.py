#!/usr/bin/env python
"""Офис: принять приходы наличных и имена отправителей от Амстердама (stdin — JSON от push_cash_to_office.py). Только вставка/обновление строк."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "finance.db"


def main() -> int:
    data = json.load(sys.stdin)
    conn = sqlite3.connect(str(DB), timeout=60)
    conn.execute("""CREATE TABLE IF NOT EXISTS zalogi_cash (
      msg_id INTEGER PRIMARY KEY, received_at TEXT, amount REAL, kind TEXT DEFAULT 'Приход наличных',
      way TEXT, cashier TEXT, text TEXT, manager TEXT, replied_at TEXT, purpose TEXT, op_type TEXT,
      customer TEXT, executor TEXT, pay_way TEXT, loaded_at TEXT)""")
    conn.execute("CREATE TABLE IF NOT EXISTS tg_senders (name TEXT PRIMARY KEY, user_id INTEGER, phone TEXT, crm_name TEXT, seen_at TEXT)")
    cols = ["msg_id", "received_at", "amount", "kind", "way", "cashier", "text", "manager", "replied_at", "purpose", "op_type", "customer", "executor", "pay_way", "loaded_at"]
    n = 0
    for r in data.get("zalogi_cash", []):
        conn.execute(f"INSERT OR REPLACE INTO zalogi_cash ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [r.get(c) for c in cols])
        n += 1
    for s in data.get("tg_senders", []):
        conn.execute("INSERT OR REPLACE INTO tg_senders (name, user_id, phone, crm_name, seen_at) VALUES (?,?,?,?,?)",
                     (s["name"], s.get("user_id"), s.get("phone"), s.get("crm_name") or "", s.get("seen_at")))
    conn.commit()
    print(f"на офис принято: приходов {n}, отправителей {len(data.get('tg_senders', []))}")
    return 0


sys.exit(main())
