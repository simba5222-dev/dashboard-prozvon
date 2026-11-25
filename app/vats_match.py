"""Какой звонок ВАТС соответствует заявке: общий разбор для фонового загрузчика записей и тестов."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any


def _ts(text: str) -> float:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def match_call(history: list[dict[str, Any]], phone10: str, created_iso: str, window_sec: int = 600,
               line10: str = "") -> dict[str, Any] | None:
    """Входящий звонок клиента с телефоном `phone10`, начавшийся в пределах окна от времени заявки.

    Если телефона клиента в заявке нет (скрытый номер), ищем по нашей линии `line10` и узкому окну.
    Берём ближайший по времени; если рядом несколько попыток, предпочитаем ту, где есть запись.
    """
    phone10 = re.sub(r"\D", "", phone10 or "")[-10:]
    line10 = re.sub(r"\D", "", line10 or "")[-10:]
    if not phone10 and not line10:
        return None
    if not phone10:
        window_sec = min(window_sec, 120)
    t0 = _ts(created_iso)
    best = None
    for v in history:
        if v.get("type") != "in":
            continue
        if phone10:
            if str(v.get("client", ""))[-10:] != phone10:
                continue
        elif str(v.get("diversion", ""))[-10:] != line10:
            continue
        d = abs(_ts(v["start"]) - t0)
        if d > window_sec:
            continue
        key = (0 if v.get("record") else 1, d)
        if best is None or key < best[0]:
            best = (key, v)
    return best[1] if best else None
