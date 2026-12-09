#!/usr/bin/env python
"""Автопривязка счетов 1С к сделкам по запросам менеджеров (раз в 10 минут, таймер на офисе).

    scripts/invoice_autobind.py            по режиму DASH_INVOICE_AUTOBIND (off | show | on)
    scripts/invoice_autobind.py --dry      только напечатать решения, ничего не слать и не писать

show: план уходит владельцу в MAX, в CRM ничего не пишется. on: счёт привязывается так же, как кнопкой на странице «Счета»
(дальше сам запускается автосчёт и отправка менеджеру); помощникам в группу — сообщение. Сомнительное (адрес/дата/несколько
подходящих) в любом режиме уходит помощникам с причиной и в CRM не пишется. Один счёт — одно решение: таблица invoice_autobind_log.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import invoice_autobind as ab  # noqa: E402
from app.config import Settings  # noqa: E402


def to_owner(s: Settings, text: str) -> None:
    import httpx
    from app.invoice_request import CA_BUNDLE
    if s.max_token and s.period_notify_user:
        httpx.post(f"{s.max_api.rstrip('/')}/messages", params={"user_id": s.period_notify_user}, json={"text": text},
                   headers={"Authorization": s.max_token}, timeout=20.0, verify=str(CA_BUNDLE) if CA_BUNDLE.exists() else True)


def to_group(s: Settings, text: str) -> None:
    from app.invoice_request import send_max
    if s.max_token and s.invoice_chat_id:
        send_max(s.max_token, s.max_api, s.invoice_chat_id, text)


def money(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ") + " ₽"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = Settings()
    mode = s.invoice_autobind
    if mode not in ("show", "on") and not a.dry:
        print("автопривязка счетов выключена (DASH_INVOICE_AUTOBIND)")
        return 0
    from app import payments_ui
    conn = payments_ui._db(s)
    conn.row_factory = sqlite3.Row
    conn.execute(ab.SCHEMA)
    conn.commit()
    done = {(r["inv_id"], r["deal_id"]) for r in conn.execute("SELECT inv_id, deal_id FROM invoice_autobind_log WHERE result IN ('bound','review','failed')")}
    shown = {(r["inv_id"], r["deal_id"]) for r in conn.execute("SELECT inv_id, deal_id FROM invoice_autobind_log WHERE result = 'shown'")}
    n = {"bound": 0, "shown": 0, "review": 0, "failed": 0}
    for d in ab.plan(conn):
        key = (d["inv_id"], str(d["deal_id"] or ""))
        head = f"счёт {d['inv_number']} на {money(d['amount'])}, {d['payer']}"
        if a.dry:
            print(d["kind"], head, "→ сделка", d["deal_number"], "запрос", d["request_id"], d["why"])
            continue
        if key in done or (d["kind"] == "bind" and mode == "show" and key in shown):
            continue
        now = datetime.now().isoformat(timespec="seconds")
        if d["kind"] == "review":
            res, note = "review", "; ".join(d["why"])
            try:
                to_group(s, f"🔎 {head} похож на запрос счёта" + (f" №{d['request_id']} по сделке №{d['deal_number']}" if d["request_id"] else "")
                         + ", но сам не привязан:\n• " + "\n• ".join(d["why"]) + "\nПроверьте и привяжите вручную на странице «Счета».")
            except Exception:  # noqa: BLE001
                logging.exception("сообщение помощникам")
                continue
        elif mode == "show":
            res, note = "shown", "ИНН, сумма, адрес и дата сошлись"
            to_owner(s, f"🔎 Автопривязка счетов, режим показа (в CRM ничего не записано)\nПривязала бы {head}\nк сделке №{d['deal_number']} (запрос №{d['request_id']}): ИНН, сумма, адрес и дата работ сошлись.")
        else:
            try:
                payments_ui._inv_set_deal(s, d["inv_id"], {"deal_id": d["deal_id"], "user": "автопривязка счёта", "confirmed": True, "number": d["deal_number"]})
                res, note = "bound", "привязан"
                to_group(s, f"✅ {head} привязан к сделке №{d['deal_number']} автоматически (запрос №{d['request_id']}: ИНН, сумма, адрес и дата работ сошлись). "
                            "Если это ошибка — смените сделку на странице «Счета».")
            except Exception as e:  # noqa: BLE001
                logging.exception("автопривязка счёта %s", d["inv_number"])
                res, note = "failed", str(e)[:200]
                to_owner(s, f"⚠️ Автопривязка счёта не удалась (счёт не тронут)\n{head}\nПричина: {note}")
        conn.execute("INSERT OR REPLACE INTO invoice_autobind_log VALUES (?,?,?,?,?,?)", (d["inv_id"], str(d["deal_id"] or ""), now, mode, res, note[:300]))
        conn.commit()
        n[res] += 1
    import threading
    for t in threading.enumerate():       # автосчёт после привязки идёт фоновым потоком: без ожидания процесс завершится раньше него
        if t.name == "invoice-auto":
            t.join(timeout=600)
    if not a.dry:
        print(f"режим {mode}: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
