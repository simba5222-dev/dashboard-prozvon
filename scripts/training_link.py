#!/usr/bin/env python
"""Привязка звонков обучения к заявкам и подбор кандидатов для новых порций (под claude).

    .venv/bin/python scripts/training_link.py --relink       привязать заявки к звонкам, уже загруженным на страницу
    .venv/bin/python scripts/training_link.py --candidates   подобрать звонки для следующей порции -> data/training/candidates.json

Решение владельца 24.11.2026: на странице обучения остаются только
  1) звонки с рекламы, по которым есть заявка;
  2) звонки, по которым заявку завёл сам сервис (признак «Создано ИИ»: просев входящих менеджерам).
Остальные звонки в список не попадают (см. `training_ui.visible`).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.collector import SynergyClient  # noqa: E402
from app.config import Settings  # noqa: E402
from app.training_orders import build_order_index, match_in_index  # noqa: E402

AD_SOURCE = "звонок с рекламы"
AI_KIND = "Создано ИИ"


def _client(s: Settings) -> SynergyClient:
    return SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                         min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)


def _start(text: str) -> datetime:
    return datetime.fromisoformat(text)


def relink(conn: sqlite3.Connection, index: dict) -> None:
    rows = conn.execute("SELECT t.call_uid, t.source, t.order_id, k.client_phone, k.started_at, s.created_order_id "
                        "FROM training_items t LEFT JOIN calls k ON k.uid = t.call_uid "
                        "LEFT JOIN screens s ON s.call_uid = t.call_uid").fetchall()
    ai = ad = none = 0
    for uid, source, order_id, phone, started, created in rows:
        if created:                                    # заявку завёл сервис
            conn.execute("UPDATE training_items SET order_id = ?, order_kind = ? WHERE call_uid = ?",
                         (str(created), AI_KIND, uid)); ai += 1
        elif source == AD_SOURCE:
            found = match_in_index(index, phone or "", _start(started)) if started else None
            if found:
                conn.execute("UPDATE training_items SET order_id = ?, order_kind = ? WHERE call_uid = ?",
                             (found["order_id"], found["kind"] or "Реклама", uid)); ad += 1
            elif not order_id:
                none += 1
        elif not order_id:
            none += 1
    conn.commit()
    print(f"привязано: заявок от сервиса {ai}, рекламных {ad}; без заявки (в список не попадут) {none}")


def candidates(conn: sqlite3.Connection, index: dict, settings: Settings, days: int) -> None:
    records = Path(settings.records_dir)
    taken = {r[0] for r in conn.execute("SELECT call_uid FROM training_items")}
    since = max((datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d"), settings.training_since)
    ads, ais = [], []
    for r in conn.execute(
            """SELECT k.uid, k.client_phone, k.started_at, k.duration_sec FROM calls k
                WHERE k.direction = 'in' AND k.duration_sec BETWEEN 40 AND 300 AND k.local_date >= ?
                  AND substr(replace(replace(replace(k.diversion,'+',''),' ',''),'-',''), -10)
                      IN (SELECT phone10 FROM lines WHERE kind = 'рекламная')""", (since,)):
        if r[0] in taken or not (records / f"{r[0]}.mp3").exists():
            continue
        found = match_in_index(index, r[1] or "", _start(r[2]))
        if found:
            ads.append({"uid": r[0], "order_id": found["order_id"], "kind": found["kind"] or "Реклама"})
    for r in conn.execute(
            """SELECT k.uid, s.created_order_id FROM screens s JOIN calls k ON k.uid = s.call_uid
                WHERE s.created_order_id IS NOT NULL AND s.created_order_id != ''
                  AND k.duration_sec BETWEEN 40 AND 300 AND k.local_date >= ?""", (since,)):
        if r[0] in taken or not (records / f"{r[0]}.mp3").exists():
            continue
        ais.append({"uid": r[0], "order_id": str(r[1]), "kind": AI_KIND})
    out = Path(settings.db_path).parent / "training" / "candidates.json"
    out.write_text(json.dumps({"ads": ads, "ai": ais, "made_at": datetime.now(timezone.utc).isoformat()},
                              ensure_ascii=False), encoding="utf-8")
    os.chmod(out, 0o664)
    print(f"кандидатов: рекламных с заявкой {len(ads)}, с заявкой от сервиса {len(ais)} -> {out}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--relink", action="store_true")
    ap.add_argument("--candidates", action="store_true")
    ap.add_argument("--days", type=int, default=14)
    args = ap.parse_args()
    if not (args.relink or args.candidates):
        ap.error("нужен --relink или --candidates")
    settings = Settings()
    conn = sqlite3.connect(settings.db_path, timeout=60)
    since = datetime.now(timezone.utc) - timedelta(days=args.days + 1)
    index = build_order_index(_client(settings), since)
    print(f"заявок в индексе: {sum(len(v) for v in index.values())}")
    if args.relink:
        relink(conn, index)
    if args.candidates:
        candidates(conn, index, settings, args.days)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
