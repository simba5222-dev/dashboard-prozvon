"""Контроль наработки техники: менеджер обязан внести часы за КАЖДЫЙ день работы (решение владельца 10.12.2026).

Сделка на этапе «Работаем», «Начало работ» (custom-11912) уже прошло. Требуемые дни: от начала до «Окончания работ»
(custom-11913, если стоит) или до вчера — что раньше. Запись за день — это любой из 31 слота `custom-478…508` вида
«дата / часы З / часы И», в том числе с нулём часов (простой). Не внесённые дни — «долг по наработке»: пока часов нет,
«Часы З», «Сумма З» и «Остаток руб З» не растут, долг по сделке не появляется.

Проверять надо все дни периода, а не только вчера: работа идёт неделями (11.12 → 25.12), менеджер должен вносить
часы за предыдущий день каждый день, а пропуск посреди периода — такая же потеря денег, как пропуск вчерашнего дня.

Слотов 31: если период длиннее, дальше работает закрытие периода (новая сделка), здесь это не лечим.
Только чтение: рассылка — отдельный шаг.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from app.narabotka_report import FIELD_START, _entry_dates, _parse_dt

FIELD_END = "custom-11913"        # «Окончание работ»
STAGE_WORK = "15770"              # «Работаем»
SCAN_WINDOW_DAYS = 45             # сделку, которую не трогали дольше, не смотрим (менеджер, не вносящий часы, её и не правит)
MAX_PERIOD_DAYS = 31              # слотов столько; дальше — закрытие периода


@dataclass
class Gap:
    deal_id: str
    number: Any
    name: str
    manager: str
    manager_id: str
    start: date
    end: date | None
    today: date
    missing: list[date] = field(default_factory=list)   # не внесённые дни периода (до вчера включительно)

    @property
    def yesterday(self) -> date:
        return self.today - timedelta(days=1)

    @property
    def overdue(self) -> list[date]:
        """Дни старше вчерашнего: срок «на следующий день» уже прошёл — это повторное напоминание, а не первое."""
        return [d for d in self.missing if d < self.yesterday]


def required_days(start: date, end: date | None, today: date, weekends: bool = True) -> list[date]:
    """Дни, за которые часы должны быть внесены к утру `today`: от начала до окончания, но не позже вчера."""
    last = today - timedelta(days=1)
    if end and end < last:
        last = end
    days, d = [], start
    while d <= last and len(days) < MAX_PERIOD_DAYS:
        if weekends or d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def gap_for(deal: dict, stage_id: str, today: date, weekends: bool = True, manager: str = "", manager_id: str = "") -> Gap | None:
    a = deal["attributes"]
    if stage_id != STAGE_WORK or a.get("archived-at") or a.get("discarded-at") or a.get("finished-at"):
        return None
    cu = a.get("customs") or {}
    s, e = _parse_dt(cu.get(FIELD_START)), _parse_dt(cu.get(FIELD_END))
    if not s:
        return None
    need = required_days(s.date(), e.date() if e else None, today, weekends)
    have = _entry_dates(cu)
    miss = [d for d in need if d not in have]
    if not miss:
        return None
    return Gap(str(deal["id"]), a.get("number"), a.get("name") or "", manager, manager_id, s.date(), e.date() if e else None, today, miss)


def find_gaps(client: Any, today: date, weekends: bool = True, max_pages: int = 60) -> list[Gap]:
    boundary = datetime.now().astimezone() - timedelta(days=SCAN_WINDOW_DAYS)
    out: list[Gap] = []
    for page in range(1, max_pages + 1):
        r = client.get("deals", per_page=50, sort="-updated-at", include="stage,responsible", **{"page[number]": page})
        rows = r.get("data") or []
        if not rows:
            break
        inc = {(i["type"], str(i["id"])): i["attributes"] for i in r.get("included") or []}
        stop = False
        for x in rows:
            u = _parse_dt(x["attributes"].get("updated-at"))
            if u and u < boundary:
                stop = True
                break
            rel = x.get("relationships") or {}
            sid = str(((rel.get("stage") or {}).get("data") or {}).get("id") or "")
            rid = str(((rel.get("responsible") or {}).get("data") or {}).get("id") or "")
            ru = inc.get(("users", rid), {})
            name = " ".join(filter(None, [ru.get("last-name"), (ru.get("first-name") or "")[:1] + "." if ru.get("first-name") else ""]))
            g = gap_for(x, sid, today, weekends, name or "не указан", rid)
            if g:
                out.append(g)
        if stop:
            break
    return out


def fmt_days(days: list[date]) -> str:
    return ", ".join(f"{d:%d.%m}" for d in days)
