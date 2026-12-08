"""Поток 5: исходящие звонки менеджеров — не попросил ли клиент технику.

Решение владельца 09.12.2026: менеджер звонит клиенту со своего номера, в
разговоре выясняется потребность в технике, а заявки в CRM нет. Это отдельный
канал: у него своя подсказка модели (`analyzer.OUT_SCREEN_PROMPT`), своя
таблица результатов и свой режим записи в CRM (`DASH_OUTBOUND_MODE`).

Режимы: `off` — не работает; `show` — только считает и показывает на странице
«Заявки из исходящих» (по умолчанию, пока канал докручивается); `live` —
ещё и заводит заявки через ту же `create_lead`, что и входящие.

Берёт только звонки, у которых уже есть расшифровка: распознавание делают
другие каналы (разбор исходящих продаж и прозвона). Свою расшифровку канал не
заказывает — это бесплатно по деньгам, но занимает видеокарту офиса.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app import analyzer, call_context
from app.config import Settings

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS out_screens (
    call_uid         TEXT PRIMARY KEY,
    verdict_json     TEXT,
    is_request       INTEGER NOT NULL DEFAULT 0,
    about_existing   INTEGER NOT NULL DEFAULT 0,
    confidence       INTEGER NOT NULL DEFAULT 0,
    mode             TEXT NOT NULL DEFAULT 'show',
    created_order_id TEXT,
    note             TEXT,
    created_at       TEXT NOT NULL
);
"""


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def candidates(conn: sqlite3.Connection, settings: Settings, since: str, until: str,
               limit: int = 0) -> list[sqlite3.Row]:
    """Исходящие активных менеджеров нужных отделов, ещё не просеянные."""
    depts = [d.strip() for d in settings.outbound_depts.split(",") if d.strip()]
    marks = ",".join("?" * len(depts))
    rows = conn.execute(
        f"""SELECT k.uid, k.vats_login, k.client_phone, k.started_at, k.local_date,
                   k.duration_sec, k.diversion, t.text AS transcript
              FROM calls k
              JOIN managers m ON m.vats_login = k.vats_login AND m.active = 1
                             AND m.is_demo = 0 AND m.dept IN ({marks})
              JOIN transcripts t ON t.call_uid = k.uid
              LEFT JOIN out_screens s ON s.call_uid = k.uid
             WHERE k.direction = 'out' AND k.local_date BETWEEN ? AND ?
               AND k.duration_sec >= ? AND s.call_uid IS NULL
               AND t.text IS NOT NULL AND length(t.text) > 40
             ORDER BY k.started_at DESC""",
        (*depts, since, until, settings.outbound_min_sec)).fetchall()
    # Исполнителям и подрядчикам по справочнику номеров заявки не заводим.
    skip = {r[0] for r in conn.execute(
        "SELECT phone10 FROM numbers WHERE category = 'исполнитель'")}
    rows = [r for r in rows if _digits(r["client_phone"])[-10:] not in skip]
    return rows[:limit] if limit else rows


def screen_one(conn: sqlite3.Connection, settings: Settings, row: sqlite3.Row,
               writer: Any = None) -> dict[str, Any]:
    uid = row["uid"]
    manager = conn.execute("SELECT * FROM managers WHERE vats_login = ?",
                           (row["vats_login"],)).fetchone()
    context = call_context.describe(call_context.build(conn, {
        "uid": uid, "direction": "out", "client_phone": row["client_phone"] or "",
        "vats_login": row["vats_login"], "diversion": _digits(row["diversion"]),
        "started_at": row["started_at"],
    }))
    verdict = analyzer.screen_outgoing(
        row["transcript"], api_key=settings.anthropic_api_key or "",
        model=settings.anthropic_model, own_company=settings.own_company,
        context=context, engine="claude")
    is_request = bool(verdict["is_request"] and not verdict["about_existing"]
                      and verdict["confidence"] >= settings.outbound_min_confidence)
    order_id = ""
    note = ""
    mode = settings.outbound_mode
    if is_request and mode == "live":
        from app.inbound import create_lead  # поздний импорт: inbound тянет много лишнего
        call = {"uid": uid, "client": row["client_phone"], "start": row["started_at"],
                "duration": row["duration_sec"], "diversion": row["diversion"]}
        result = create_lead(conn, settings, call, manager, verdict, row["transcript"],
                             row["local_date"], writer)
        order_id = str(result.get("order") or "")
        note = str(result.get("note") or ("дописана существующая заявка" if result.get("enriched") else ""))
    conn.execute(
        """INSERT OR REPLACE INTO out_screens
           (call_uid, verdict_json, is_request, about_existing, confidence, mode,
            created_order_id, note, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (uid, json.dumps(verdict, ensure_ascii=False), int(is_request),
         int(verdict["about_existing"]), verdict["confidence"], mode, order_id or None,
         note, datetime.now(timezone.utc).isoformat()))
    conn.commit()
    return {"uid": uid, "request": is_request, "order": order_id, "note": note}


def run(conn: sqlite3.Connection, settings: Settings, days: int = 1, limit: int = 0) -> dict[str, int]:
    ensure(conn)
    if settings.outbound_mode == "off":
        return {"off": 1}
    until = (datetime.now(timezone.utc) + timedelta(hours=settings.timezone_offset_hours)).date()
    since = until - timedelta(days=max(days - 1, 0))
    rows = candidates(conn, settings, since.isoformat(), until.isoformat(), limit)
    writer = None
    if settings.outbound_mode == "live":
        from app.collector import SynergyClient
        from app.crm_write import CrmWriter
        writer = CrmWriter(SynergyClient(base_url=settings.synergy_url,
                                         token=settings.synergy_api_token), apply=True)
    done = found = 0
    for row in rows:
        try:
            result = screen_one(conn, settings, row, writer)
        except Exception:  # noqa: BLE001 — один плохой звонок не должен ронять пачку
            logger.exception("исходящий %s не просеян", row["uid"])
            continue
        done += 1
        found += int(result["request"])
    logger.info("поток 5: просеяно %s, найдено заявок %s (режим %s)", done, found, settings.outbound_mode)
    return {"screened": done, "requests": found}
