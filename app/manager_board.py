"""Личный дашборд менеджера (03.12.2026, по просьбе владельца: сначала для Кудрина Ивана).

Менеджер видит за выбранный день:
  * сколько звонков сделано и насколько это отличается от плана (у Кудрина план — 60 исходящих, `managers.plan_calls`);
  * сколько задач он поставил и сколько у него просрочено (живой запрос в Synergy, `diaries`);
  * сколько заявок создано и сколько сделок в работе, по какой технике (`order_index` и живые `deals`);
  * проблемные места в разговорах: что не получилось, цитата и как сказать лучше (разбор `coach_calls`).

Данные из Synergy берутся живым запросом и держатся в памяти 5 минут: страницу открывают чаще, чем нужно дёргать CRM (лимит запросов общий).
Сбой Synergy не роняет страницу: блок помечается «нет данных из CRM», остальное показывается.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections import Counter
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

TTL = 300
_cache: dict[tuple, tuple[float, Any]] = {}

SKILL_LABELS = {
    "intro": "представился", "history": "напомнил о прошлой работе", "need": "выяснил потребность", "objects": "узнал объекты",
    "decision": "узнал, кто решает", "price": "цена и условия", "upsell": "предложил ещё технику", "objection": "отработал возражение",
    "next_step": "договорился о следующем контакте", "escalation": "подключил руководителя", "tone": "тон разговора",
}
CLOSED_KINDS = {"won", "lost"}
CLOSED_STAGES = {"Работа завершена", "Период закрыт"}      # у этих этапов kind пустой, но сделка уже не в работе


def _cached(key: tuple, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < TTL:
        return hit[1]
    value = fn()
    _cache[key] = (now, value)
    return value


def calls_block(conn: sqlite3.Connection, login: str, day: str, plan: int, threshold: int) -> dict[str, Any]:
    r = conn.execute(
        """SELECT SUM(direction='out'), SUM(direction='out' AND duration_sec >= ?), SUM(direction='out' AND duration_sec < ?),
                  SUM(direction='in'), COALESCE(SUM(CASE WHEN direction='out' AND duration_sec >= ? THEN duration_sec END), 0)
             FROM calls WHERE vats_login = ? AND local_date = ?""", (threshold, threshold, threshold, login, day)).fetchone()
    made, talks, short, incoming, talk_sec = (int(x or 0) for x in r)
    diff = made - plan
    return {"made": made, "talks": talks, "short": short, "incoming": incoming, "talk_min": round(talk_sec / 60),
            "plan": plan, "diff": diff, "percent": min(100, round(100 * made / plan)) if plan else 0, "left": max(0, plan - made)}


def orders_block(conn: sqlite3.Connection, synergy_user: str, day: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT number, equipment, created_at FROM order_index WHERE responsible_id = ? AND substr(created_at, 1, 10) = ? ORDER BY created_at",
        (str(synergy_user), day)).fetchall()
    items = [{"number": r["number"], "equipment": r["equipment"] or "техника не указана", "time": str(r["created_at"])[11:16]} for r in rows]
    return {"count": len(items), "rows": items}


def tasks_block(client: Any, synergy_user: str, day: str) -> dict[str, Any]:
    """Поставлено сегодня (автор — менеджер) и просрочено (ответственный — менеджер)."""
    uid = str(synergy_user)

    def read() -> dict[str, Any]:
        made = client.get("diaries", per_page=100, sort="-created-at", **{"filter[initiator-id]": uid})
        today = [t for t in made.get("data") or [] if str((t.get("attributes") or {}).get("created-at") or "")[:10] == day]
        over = client.get("diaries", per_page=100, sort="-due-date", include="contact", **{"filter[responsible-id]": uid, "filter[status]": "overdue"})
        names = {str(i["id"]): str((i.get("attributes") or {}).get("as-string") or "") for i in over.get("included") or [] if i.get("type") == "contacts"}
        late = []
        for t in over.get("data") or []:
            a = t.get("attributes") or {}
            ref = ((t.get("relationships") or {}).get("contact") or {}).get("data")
            late.append({"name": str(a.get("name") or "задача"), "due": str(a.get("due-date") or "")[:10], "client": names.get(str(ref["id"]), "") if ref else ""})
        opened = client.get("diaries", per_page=1, **{"filter[responsible-id]": uid, "filter[status]": "opened"}).get("meta", {}).get("record-count", 0)
        return {"made": len(today), "overdue": int((over.get("meta") or {}).get("record-count") or len(late)), "open": int(opened), "late": late[:8]}
    return _cached(("tasks", uid, day), read)


def deals_block(client: Any, synergy_user: str, day: str) -> dict[str, Any]:
    """Сделки менеджера, которых коснулись сегодня и которые ещё не закрыты (не выиграны и не проиграны), по виду техники."""
    uid = str(synergy_user)

    def read() -> dict[str, Any]:
        items = []
        for page in range(1, 6):
            q = client.get("deals", per_page=50, page=page, sort="-updated-at", include="stage,transport-type", **{"filter[responsible-id]": uid})
            inc = {(i["type"], str(i["id"])): i.get("attributes") or {} for i in q.get("included") or []}
            rows = q.get("data") or []
            old = False
            for d in rows:
                a = d.get("attributes") or {}
                if str(a.get("updated-at") or "")[:10] < day:
                    old = True
                    continue
                rel = d.get("relationships") or {}
                st = (rel.get("stage") or {}).get("data")
                tt = (rel.get("transport-type") or {}).get("data")
                stage = inc.get((st["type"], str(st["id"])), {}) if st else {}
                if str(stage.get("kind") or "") in CLOSED_KINDS or str(stage.get("name") or "") in CLOSED_STAGES:
                    continue
                items.append({"name": str(a.get("name") or ""), "stage": str(stage.get("name") or ""),
                              "equipment": str(inc.get((tt["type"], str(tt["id"])), {}).get("name") or "техника не указана") if tt else "техника не указана"})
            if old or len(rows) < 50:
                break
        by = Counter(i["equipment"] for i in items)
        return {"count": len(items), "by_equipment": by.most_common(), "rows": items[:12]}
    return _cached(("deals", uid, day), read)


def problems_block(conn: sqlite3.Connection, login: str, day: str) -> dict[str, Any]:
    """Проблемные места по разобранным разговорам дня: что не получилось, цитата, как сказать лучше."""
    rows = conn.execute(
        """SELECT c.call_uid, c.result_json, k.started_at, k.client_phone, k.duration_sec
             FROM coach_calls c JOIN calls k ON k.uid = c.call_uid
            WHERE c.vats_login = ? AND c.local_date = ? ORDER BY k.started_at""", (login, day)).fetchall()
    calls = []
    weak: Counter = Counter()
    for r in rows:
        try:
            a = json.loads(r["result_json"] or "{}")
        except ValueError:
            continue
        if not a.get("relevant"):
            continue
        bad = [b for b in a.get("bad") or [] if b.get("what")]
        low = [SKILL_LABELS.get(k, k) for k, v in (a.get("skills") or {}).items() if v == 0]
        for k in low:
            weak[k] += 1
        try:
            when = (datetime.fromisoformat(str(r["started_at"])).replace(tzinfo=None) + _TZ).strftime("%H:%M")
        except ValueError:
            when = str(r["started_at"])[11:16]
        calls.append({"uid": r["call_uid"], "time": when, "phone": r["client_phone"], "sec": int(r["duration_sec"] or 0),
                      "summary": a.get("summary") or "", "outcome": a.get("outcome") or "", "bad": bad, "low": low,
                      "attention": a.get("attention") or "", "lost": bool(a.get("lost_chance")),
                      "needs_owner": a.get("needs_owner") or ""})
    flagged = [c for c in calls if c["bad"] or c["lost"] or c["attention"]]
    return {"analysed": len(calls), "calls": flagged, "weak": weak.most_common(4), "lost": sum(1 for c in calls if c["lost"])}


from datetime import timedelta  # noqa: E402

_TZ = timedelta(hours=3)


def build(conn: sqlite3.Connection, settings: Any, vats_login: str, day: str, client: Any | None = None) -> dict[str, Any]:
    m = conn.execute("SELECT display_name, synergy_user, plan_calls FROM managers WHERE vats_login = ?", (vats_login,)).fetchone()
    plan = int((m["plan_calls"] if m else None) or settings.plan_calls_per_day)
    board: dict[str, Any] = {"calls": calls_block(conn, vats_login, day, plan, settings.talk_threshold_sec),
                             "problems": problems_block(conn, vats_login, day), "tasks": None, "deals": None,
                             "orders": orders_block(conn, m["synergy_user"], day) if m and m["synergy_user"] else {"count": 0, "rows": []},
                             "crm_error": ""}
    if client is not None and m and m["synergy_user"]:
        for key, fn in (("tasks", tasks_block), ("deals", deals_block)):
            try:
                board[key] = fn(client, m["synergy_user"], day)
            except Exception as exc:  # noqa: BLE001
                logger.warning("дашборд менеджера %s: %s не прочитались: %s", vats_login, key, exc)
                board["crm_error"] = "Часть данных из CRM сейчас недоступна — обновите страницу через пару минут."
    return board
