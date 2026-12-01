"""Загрузка месячного отчёта ЗП из Excel в «УАТ-Тест» для сверки. Данные читаются со стандартного входа (JSON).

    python scripts/import_uat_excel.py < отчёт.json      # {"label","manager_id","manager_name","rows":[...],"svod":{...}}
Строки — колонки листа месяца (A…AL) как в файле; в CRM и УАТ ничего не пишется.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings  # noqa: E402
from app.uat_test import _db, import_excel_report  # noqa: E402

p = json.load(sys.stdin)
conn = _db(get_settings())
print("загружено строк:", import_excel_report(conn, p["label"], p["manager_id"], p["manager_name"], p["rows"], p["svod"]))
