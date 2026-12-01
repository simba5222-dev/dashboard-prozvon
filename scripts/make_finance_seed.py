"""Копия финансовых таблиц из рабочей базы дашборда в отдельный файл для офисного сервера (только чтение рабочей базы).

    sudo -u claude .venv/bin/python scripts/make_finance_seed.py data/finance_seed/finance.db
Список таблиц — то, что читают и пишут платежи, счета, закрытие периода, запрос счёта/УПД и УАТ-Тест (см. docs/plan-perenos-finansov-na-ofis.md)."""
import os
import sqlite3
import sys

TABLES = ["inv_cache", "inv_manager", "invoice_requests", "invoice_files", "manager_max", "managers", "max_state", "group_commands", "webhook_busy",
          "pay_cache", "pay_deals", "pay_allocations", "pay_flags", "pay_busy", "pay_meta", "pay_post", "period_closings", "period_meta", "deal_adjust",
          "freight_deals", "zalogi_cash", "company_balances", "company_index", "onec_invoices_loaded", "onec_payments_linked", "onec_payments_loaded",
          "uat_1c", "uat_cz", "uat_deals", "uat_log", "uat_meta", "uat_mgr", "uat_people", "uat_review", "uat_shares", "uat_signoff", "uat_tax", "uat_users"]

src_path, dst_path = "data/dashboard.db", sys.argv[1]
os.makedirs(os.path.dirname(dst_path), exist_ok=True)
if os.path.exists(dst_path):
    os.remove(dst_path)
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
dst = sqlite3.connect(dst_path)
dst.execute("ATTACH ? AS s", (f"file:{src_path}?mode=ro",)) if False else None
total = 0
for t in TABLES:
    row = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
    if not row:
        print(f"  нет таблицы {t}: пропущена")
        continue
    dst.execute(row[0])
    cols = [r[1] for r in src.execute(f"PRAGMA table_info({t})")]
    rows = src.execute(f"SELECT {','.join(cols)} FROM {t}").fetchall()
    if rows:
        dst.executemany(f"INSERT INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows)
    for (isql,) in src.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (t,)):
        dst.execute(isql)
    total += len(rows)
    print(f"  {t:24s} {len(rows):7d}")
dst.commit()
dst.close()
print("готово, строк всего:", total, "размер:", os.path.getsize(dst_path) // 1024, "КБ")
