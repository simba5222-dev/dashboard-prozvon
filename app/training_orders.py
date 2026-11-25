"""Какая заявка в CRM относится к звонку — для страницы обучения.

У звонка в Synergy нет связи с заявкой, поэтому ищем по тем же признакам, что и разбор
рекламных звонков: телефон клиента в заявке (`custom-276`) и время создания заявки рядом
с началом звонка. Заявки отдаются списком от новых к старым (фильтр по номеру Synergy
молча игнорирует), поэтому листаем страницы, пока не уйдём глубже времени звонка.
Если однозначно не нашли — не угадываем: сотрудник укажет заявку сам.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

PAGE = 50
MAX_PAGES = 40


def _digits(x: Any) -> str:
    return re.sub(r"\D", "", str(x or ""))[-10:]


def _when(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def find_order_for_call(conn: sqlite3.Connection, client: Any, call_uid: str,
                        max_pages: int = MAX_PAGES) -> dict[str, Any] | None:
    row = conn.execute("SELECT client_phone, started_at FROM calls WHERE uid = ?", (call_uid,)).fetchone()
    if row is None:
        return None
    phone = _digits(row[0])
    start = _when(row[1])
    if len(phone) < 10 or start is None:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    best: tuple[float, dict[str, Any]] | None = None
    for page in range(1, max_pages + 1):
        data = client.get("orders", per_page=PAGE, sort="-created-at", **{"page[number]": page})
        items = data.get("data") or []
        if not items:
            break
        oldest: datetime | None = None
        for item in items:
            attrs = item.get("attributes") or {}
            created = _when(attrs.get("created-at") or "")
            if created is None:
                continue
            oldest = created if oldest is None or created < oldest else oldest
            customs = attrs.get("customs") or {}
            if _digits(customs.get("custom-276")) != phone:
                continue
            delta = (created - start).total_seconds()
            # заявку создаёт телефония в первую секунду звонка; менеджер мог завести и позже
            if -300 <= delta <= 3600:
                score = abs(delta)
                if best is None or score < best[0]:
                    best = (score, {"order_id": str(item["id"]), "number": attrs.get("number"),
                                    "created_at": attrs.get("created-at") or ""})
        if oldest is not None and oldest < start - timedelta(minutes=10):
            break
    return best[1] if best else None


def resolve_order_input(client: Any, text: str, max_pages: int = 20) -> str | None:
    """Номер заявки от сотрудника → id в API. Принимает id, «№110291» или ссылку из адресной строки."""
    t = (text or "").strip()
    m = re.search(r"/orders/(\d+)", t)
    if m:
        return m.group(1)
    digits = re.sub(r"\D", "", t)
    if not digits:
        return None
    if int(digits) >= 500000:        # id вида 737371
        return digits
    for page in range(1, max_pages + 1):   # «№ заявки» вида 110291
        data = client.get("orders", per_page=PAGE, sort="-created-at", **{"page[number]": page})
        items = data.get("data") or []
        if not items:
            break
        for item in items:
            if str((item.get("attributes") or {}).get("number")) == digits:
                return str(item["id"])
    return None


def build_order_index(client: Any, since: datetime, max_pages: int = 60) -> dict[str, list[dict[str, Any]]]:
    """Заявки, созданные после `since`, по телефону клиента: один обход CRM на весь подбор звонков.

    Каждая запись — id, номер, время создания и признак (`custom-26243`: Реклама / Создано ИИ / пусто).
    """
    index: dict[str, list[dict[str, Any]]] = {}
    for page in range(1, max_pages + 1):
        data = client.get("orders", per_page=PAGE, sort="-created-at", **{"page[number]": page})
        items = data.get("data") or []
        if not items:
            break
        oldest = None
        for item in items:
            attrs = item.get("attributes") or {}
            created = _when(attrs.get("created-at") or "")
            if created is None:
                continue
            oldest = created if oldest is None or created < oldest else oldest
            customs = attrs.get("customs") or {}
            kind = customs.get("custom-26243")
            kind = kind[0] if isinstance(kind, list) and kind else (kind or "")
            index.setdefault(_digits(customs.get("custom-276")), []).append(
                {"order_id": str(item["id"]), "number": attrs.get("number"), "created": created, "kind": str(kind)})
        if oldest is not None and oldest < since:
            break
    return index


def match_in_index(index: dict[str, list[dict[str, Any]]], phone10: str, start: datetime) -> dict[str, Any] | None:
    """Заявка клиента, созданная от 5 минут до звонка и до часа после его начала (ближайшая по времени)."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    best = None
    for o in index.get(_digits(phone10), []):
        delta = (o["created"] - start).total_seconds()
        if -300 <= delta <= 3600 and (best is None or abs(delta) < best[0]):
            best = (abs(delta), o)
    return best[1] if best else None
