#!/usr/bin/env python
"""Передать приходы наличных (zalogi_cash) и имена отправителей (tg_senders) из Амстердама на офис.

Группу «ЗАЛОГИ 2.0» читает Амстердам (там сессия Telegram), а страница «Наличные» работает на офисе (finance-web) и видит
только свою базу: после переноса финансов 04.12.2026 новые приходы туда не доезжали. Запускать под `agent` (ключ к офису только у него).

    scripts/push_cash_to_office.py [--since 2026-11-16]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-16")
    a = ap.parse_args()
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    data = {"zalogi_cash": [dict(r) for r in conn.execute("SELECT * FROM zalogi_cash WHERE substr(received_at,1,10) >= ?", (a.since,))],
            "tg_senders": [dict(r) for r in conn.execute("SELECT * FROM tg_senders")],
            "zalogi_out": [dict(r) for r in conn.execute("SELECT * FROM zalogi_out")]}
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "office",
                        "cd /home/user/finance && .venv/bin/python scripts/import_cash.py"],
                       input=json.dumps(data, ensure_ascii=False), capture_output=True, text=True, timeout=120)
    print(r.stdout.strip() or r.stderr.strip())
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
