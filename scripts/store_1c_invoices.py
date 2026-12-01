#!/usr/bin/env python
"""Кладёт выгрузку счетов 1С (JSON с офиса) в базу дашборда для автосчёта: таблица onec_invoice_json. Только запись в нашу базу.

    sudo -u claude .venv/bin/python scripts/store_1c_invoices.py --file data/payments/invoices_auto.json
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import invoice_auto  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import connect  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--file", required=True)
a = ap.parse_args()
conn = connect(get_settings().db_path)
print("сохранено счетов 1С для автосчёта:", invoice_auto.store(conn, json.load(open(a.file, encoding="utf-8"))))
