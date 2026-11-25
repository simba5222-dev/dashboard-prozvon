"""Новые заявки по звонкам сразу попадают в список страницы обучения.

Заявка появляется в списке двумя путями, оба безопасны для повтора:
- вебхук из Synergy («при создании заявки») -> `POST /training/hook/order`;
- опрос новых заявок раз в минуту (`poll_once`): работает и без настройки вебхука в CRM.

В список идут только заявки по звонку с рекламы (наш номер в `custom-278` из справочника
`lines` с видом «рекламная», или признак «Реклама») и заявки, которые завёл сервис («Создано
ИИ»), созданные с даты `training_since`. Запись звонка может появиться позже: заявка создаётся
в первую секунду разговора, а запись и длительность приходят после него, поэтому звонок
подцепляется к строке потом (`attach_call`). До тех пор в карточке текст берётся из самой
заявки (транскрипт, который записал разбор), а плеер показывает, что записи ещё нет.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db import save_training_item, save_training_order

logger = logging.getLogger(__name__)
AD_SOURCE = "звонок с рекламы"
AI_SOURCE = "заявка создана ИИ"
AI_KIND = "Создано ИИ"
PENDING_MINUTES = 30        # столько ждём, что признак «реклама» проставится позже создания заявки
MSK = timezone(timedelta(hours=3))


def _digits10(x: Any) -> str:
    return re.sub(r"\D", "", str(x or ""))[-10:]


def _when(text: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _first(x: Any) -> str:
    if isinstance(x, list):
        return str(x[0]) if x else ""
    return str(x or "")


def classify(conn: sqlite3.Connection, item: dict[str, Any], since: str) -> str:
    """'ad' | 'ai' | 'wait' (признак мог ещё не проставиться) | 'skip'."""
    attrs = item.get("attributes") or {}
    created = _when(attrs.get("created-at") or "")
    if created is None or created.astimezone(MSK).strftime("%Y-%m-%d") < since:
        return "skip"
    customs = attrs.get("customs") or {}
    if _first(customs.get("custom-26243")) == AI_KIND:
        return "ai"
    line = _digits10(customs.get("custom-278"))
    is_ad_line = bool(line) and conn.execute(
        "SELECT 1 FROM lines WHERE phone10 = ? AND kind = 'рекламная'", (line,)).fetchone() is not None
    if is_ad_line or _first(customs.get("custom-26243")) == "Реклама" or "Реклама" in _first(customs.get("custom-28739")):
        return "ad"
    age = datetime.now(timezone.utc) - created
    return "wait" if age < timedelta(minutes=PENDING_MINUTES) else "skip"


def find_call(conn: sqlite3.Connection, phone: str, created: datetime) -> sqlite3.Row | None:
    """Звонок клиента, к которому относится заявка: начался в пределах от 2 минут до 10 минут от её создания."""
    rows = conn.execute("SELECT uid, started_at, duration_sec, vats_login, direction FROM calls "
                        "WHERE substr(replace(replace(replace(client_phone,'+',''),' ',''),'-',''), -10) = ? "
                        "AND direction = 'in' AND local_date >= ?",
                        (phone, (created - timedelta(days=1)).astimezone(MSK).strftime("%Y-%m-%d"))).fetchall()
    best = None
    for r in rows:
        t = _when(r["started_at"])
        if t is None:
            continue
        delta = (t - created).total_seconds()
        if -600 <= delta <= 120 and (best is None or abs(delta) < best[0]):
            best = (abs(delta), r)
    return best[1] if best else None


def ingest_item(conn: sqlite3.Connection, item: dict[str, Any], since: str) -> str:
    """Занести заявку в список обучения, если она подходит. Возвращает решение."""
    order_id = str(item["id"])
    decision = classify(conn, item, since)
    seen = conn.execute("SELECT decision FROM training_seen WHERE order_id = ?", (order_id,)).fetchone()
    if seen and seen[0] in ("added", "skip") or (seen and seen[0] == "wait" and decision == "wait"):
        return seen[0]
    now = datetime.now(timezone.utc).isoformat()
    if decision in ("wait", "skip"):
        conn.execute("INSERT OR REPLACE INTO training_seen (order_id, decision, at) VALUES (?, ?, ?)",
                     (order_id, decision, now))
        conn.commit()
        return decision
    attrs = item.get("attributes") or {}
    customs = attrs.get("customs") or {}
    created = _when(attrs.get("created-at") or "")
    phone = _digits10(customs.get("custom-276"))
    # заявка уже есть в списке (звонок обработан порцией раньше)
    if conn.execute("SELECT 1 FROM training_items WHERE order_id = ?", (order_id,)).fetchone():
        conn.execute("INSERT OR REPLACE INTO training_seen (order_id, decision, at) VALUES (?, 'added', ?)", (order_id, now))
        conn.commit()
        return "added"
    call = find_call(conn, phone, created) if phone and created else None
    uid = call["uid"] if call and not conn.execute(
        "SELECT 1 FROM training_items WHERE call_uid = ?", (call["uid"],)).fetchone() else f"ord{order_id}"
    manager = ""
    if call and call["vats_login"]:
        row = conn.execute("SELECT display_name FROM managers WHERE vats_login = ?", (call["vats_login"],)).fetchone()
        manager = (row[0] if row else call["vats_login"]) or ""
    save_training_item(conn, call_uid=uid, batch=0, position=0, source=AI_SOURCE if decision == "ai" else AD_SOURCE,
                       direction="in", duration_sec=int(call["duration_sec"] or 0) if call else 0,
                       started_at=(call["started_at"] if call else attrs.get("created-at")) or "", manager=manager,
                       draft_json="[]")
    save_training_order(conn, uid, order_id)
    conn.execute("UPDATE training_items SET order_kind = ? WHERE call_uid = ?",
                 (AI_KIND if decision == "ai" else (_first(customs.get("custom-26243")) or "Реклама"), uid))
    conn.execute("INSERT OR REPLACE INTO training_seen (order_id, decision, at) VALUES (?, 'added', ?)", (order_id, now))
    conn.commit()
    logger.info("обучение: заявка %s добавлена в список (%s, звонок %s)", order_id, decision, uid)
    return "added"


def attach_call(conn: sqlite3.Connection, uid: str, order_phone: str, order_created: str) -> str:
    """Подцепить настоящий звонок к строке-заявке `ord<id>`, когда звонок появился в базе. Возвращает uid."""
    if not uid.startswith("ord"):
        return uid
    created = _when(order_created)
    call = find_call(conn, _digits10(order_phone), created) if created else None
    if call is None or conn.execute("SELECT 1 FROM training_items WHERE call_uid = ?", (call["uid"],)).fetchone():
        return uid
    conn.execute("UPDATE training_items SET call_uid = ?, duration_sec = ?, started_at = ? WHERE call_uid = ?",
                 (call["uid"], int(call["duration_sec"] or 0), call["started_at"], uid))
    conn.commit()
    return call["uid"]


def poll_once(conn: sqlite3.Connection, client: Any, since: str, max_pages: int = 3) -> dict[str, int]:
    """Одна проверка CRM: самые новые заявки (3 страницы по 50 хватает на сутки пропуска)."""
    counts = {"added": 0, "wait": 0, "skip": 0, "seen": 0}
    for page in range(1, max_pages + 1):
        data = client.get("orders", per_page=50, sort="-created-at", **{"page[number]": page})
        items = data.get("data") or []
        if not items:
            break
        oldest = None
        for item in items:
            created = _when((item.get("attributes") or {}).get("created-at") or "")
            oldest = created if created and (oldest is None or created < oldest) else oldest
            before = conn.execute("SELECT decision FROM training_seen WHERE order_id = ?", (str(item["id"]),)).fetchone()
            res = ingest_item(conn, item, since)
            if before and before[0] == res:
                counts["seen"] += 1
            else:
                counts[res] = counts.get(res, 0) + 1
        if oldest is not None and oldest.astimezone(MSK).strftime("%Y-%m-%d") < since:
            break
    return counts


def loop(settings: Any, make_client: Any, connect: Any) -> None:
    """Фоновый поток дашборда: раз в `training_poll_sec` секунд ищет новые заявки. Сбой не убивает поток."""
    conn = connect(settings.db_path)
    while True:
        try:
            counts = poll_once(conn, make_client(settings), settings.training_since)
            if counts.get("added"):
                logger.info("обучение: новых заявок в списке %s", counts["added"])
        except Exception:  # noqa: BLE001 - любая ошибка сети/базы: логируем и пробуем в следующий раз
            logger.exception("обучение: опрос новых заявок не удался")
        time.sleep(max(15, int(settings.training_poll_sec)))
