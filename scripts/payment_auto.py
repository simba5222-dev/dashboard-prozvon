#!/usr/bin/env python
"""Автопривязка входящих платежей к сделкам по номеру счёта в назначении (запуск таймером, раз в 10 минут на офисе).

    scripts/payment_auto.py                 по режиму DASH_PAYMENT_AUTO (off | show | on)
    scripts/payment_auto.py --only 93315    один платёж (для пробы)
    scripts/payment_auto.py --days 30       глубже (по умолчанию 14 дней)

show: план уходит владельцу в MAX, в CRM ничего не пишется. on: платёж разносится так же, как кнопкой на странице «Платежи»
(с откатом при сбое; отмена — «Отменить разноску»). Один платёж обрабатывается один раз: результат в таблице pay_auto_log.
Люди видят в описании платежа метку «[разнос …] … автопривязка».
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import payment_auto as pa  # noqa: E402
from app.config import Settings  # noqa: E402

SCHEMA = "CREATE TABLE IF NOT EXISTS pay_auto_log (payment_id TEXT PRIMARY KEY, at TEXT NOT NULL, mode TEXT, result TEXT, note TEXT)"


def notify(s: Settings, text: str) -> None:
    import httpx
    from app.invoice_request import CA_BUNDLE
    if s.max_token and s.period_notify_user:
        httpx.post(f"{s.max_api.rstrip('/')}/messages", params={"user_id": s.period_notify_user}, json={"text": text},
                   headers={"Authorization": s.max_token}, timeout=20.0, verify=str(CA_BUNDLE) if CA_BUNDLE.exists() else True)


def money(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ") + " ₽"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--days", type=int, default=14)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = Settings()
    mode = s.payment_auto
    if mode not in ("show", "on"):
        print("автопривязка платежей выключена (DASH_PAYMENT_AUTO)")
        return 0
    from app import payments_ui
    conn = payments_ui._db(s)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    cl = payments_ui._client(s)
    since = (datetime.now() - timedelta(days=a.days)).strftime("%Y-%m-%d")
    q = "SELECT * FROM pay_cache WHERE direction='income' AND deal_id IS NULL AND status='not_executed' AND op_at >= ?"
    rows = conn.execute(q + (" AND id = ?" if a.only else ""), (since, a.only) if a.only else (since,)).fetchall()
    done = {r[0] for r in conn.execute("SELECT payment_id FROM pay_auto_log WHERE result IN ('allocated','shown')")}
    n_ok = n_skip = 0
    for pay in rows:
        if pay["id"] in done and not a.only:
            continue
        if conn.execute("SELECT 1 FROM pay_flags WHERE payment_id = ?", (pay["id"],)).fetchone():
            continue   # человек отметил «нужно уточнить» — не трогаем
        if conn.execute("SELECT 1 FROM pay_other WHERE payment_id = ? AND state = 'other'", (pay["id"],)).fetchone():
            continue   # помощник перенёс в «Прочие» (другое подразделение) — автоматика не трогает
        try:
            r = pa.plan(conn, cl, pay)
        except Exception as e:  # noqa: BLE001
            logging.exception("план платежа %s", pay["id"])
            r = {"ok": False, "why": f"ошибка расчёта: {str(e)[:100]}"}
        head = f"платёж №{pay['number']} от {str(pay['op_at'])[:10]} на {money(float(pay['amount']))}, {pay['payer_name']}"
        if not r["ok"]:
            n_skip += 1
            conn.execute("INSERT OR REPLACE INTO pay_auto_log VALUES (?,?,?,?,?)", (pay["id"], datetime.now().isoformat(timespec="seconds"), mode, "skipped", r["why"][:300]))
            conn.commit()
            continue
        if mode == "show":
            notify(s, f"🔎 Автопривязка, режим показа (в CRM ничего не записано)\n{head}\nРазнесла бы: {r['note']}")
            res = "shown"
        else:
            try:
                payments_ui._allocate(s, pay["id"], {"user": "автопривязка", "parts": r["parts"]})
                notify(s, f"✅ Платёж привязан автоматически\n{head}\n{r['note']}\nОтменить можно на странице «Платежи» → «Разнесённые» → «Отменить разноску».")
                res = "allocated"
            except Exception as e:  # noqa: BLE001
                logging.exception("автопривязка платежа %s", pay["id"])
                notify(s, f"⚠️ Автопривязка не удалась (платёж не тронут)\n{head}\n{r['note']}\nПричина: {str(e)[:200]}")
                res = "failed"
        conn.execute("INSERT OR REPLACE INTO pay_auto_log VALUES (?,?,?,?,?)", (pay["id"], datetime.now().isoformat(timespec="seconds"), mode, res, r["note"][:300]))
        conn.commit()
        n_ok += 1
    print(f"режим {mode}: платежей без сделки {len(rows)}, подходящих {n_ok}, оставлено людям {n_skip}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
