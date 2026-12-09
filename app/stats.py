"""Подсчёты по звонкам. Ничего не ходит в сеть — только чтение из SQLite.

Дневные итоги намеренно не материализуются в отдельную таблицу: строк мало,
запрос дешёвый, а лишняя таблица — это ещё одно место, где данные разъезжаются.
"""

from __future__ import annotations

import json

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.db import CARD_FIELDS, order_comments as db_order_comments
from app.search_calls import VERDICT_LABEL


def local_now(offset_hours: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=offset_hours)


def local_parts(started_at: str, offset_hours: int) -> tuple[str, int]:
    """Из времени ВАТС (UTC) получить местную дату и час."""
    raw = started_at.replace("Z", "+00:00")
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(timezone.utc) + timedelta(hours=offset_hours)
    return local.strftime("%Y-%m-%d"), local.hour


@dataclass
class ManagerDay:
    """Итог дня по одному менеджеру."""

    vats_login: str
    display_name: str
    plan: int
    total: int = 0            # все исходящие
    talked: int = 0           # дольше порога — «поговорил»
    short: int = 0            # короче порога — «не дозвонился»
    talk_seconds: int = 0
    by_hour: dict[int, int] = field(default_factory=dict)
    checked: int = 0          # по скольким состоявшимся карточка проверена
    filled: dict[str, int] = field(default_factory=dict)
    is_demo: bool = False

    @property
    def plan_percent(self) -> int:
        return round(self.total / self.plan * 100) if self.plan else 0

    @property
    def talk_minutes(self) -> int:
        return round(self.talk_seconds / 60)

    @property
    def avg_talk_sec(self) -> int:
        return round(self.talk_seconds / self.talked) if self.talked else 0

    @property
    def discipline_percent(self) -> int:
        """Доля состоявшихся звонков, по которым карточка заполнена полностью."""
        if not self.checked:
            return 0
        full = min(self.filled.values()) if self.filled else 0
        return round(full / self.checked * 100)


def managers(conn: sqlite3.Connection, dept: str = "прозвон") -> list[sqlite3.Row]:
    """Сотрудники отдела. По умолчанию — прозвон: его считает весь дашборд."""
    return conn.execute(
        "SELECT * FROM managers WHERE active = 1 AND dept = ? ORDER BY display_name",
        (dept,),
    ).fetchall()


def day_summary(
    conn: sqlite3.Connection,
    day: str,
    *,
    default_plan: int,
    threshold_sec: int,
) -> list[ManagerDay]:
    """Итоги за один день по всем активным менеджерам."""
    result: list[ManagerDay] = []
    for m in managers(conn):
        md = ManagerDay(
            vats_login=m["vats_login"],
            display_name=m["display_name"],
            plan=m["plan_calls"] or default_plan,
            is_demo=bool(m["is_demo"]),
        )
        rows = conn.execute(
            """
            SELECT local_hour, duration_sec FROM calls
            WHERE local_date = ? AND vats_login = ? AND direction = 'out'
            """,
            (day, m["vats_login"]),
        ).fetchall()
        for r in rows:
            md.total += 1
            md.by_hour[r["local_hour"]] = md.by_hour.get(r["local_hour"], 0) + 1
            if r["duration_sec"] >= threshold_sec:
                md.talked += 1
                md.talk_seconds += r["duration_sec"]
            else:
                md.short += 1

        checks = conn.execute(
            """
            SELECT c.* FROM card_checks c
            JOIN calls k ON k.uid = c.call_uid
            WHERE k.local_date = ? AND k.vats_login = ? AND k.direction = 'out'
              AND k.duration_sec >= ?
            """,
            (day, m["vats_login"], threshold_sec),
        ).fetchall()
        md.checked = len(checks)
        for column, _ in CARD_FIELDS:
            md.filled[column] = sum(1 for c in checks if c[column])
        result.append(md)
    return result


def calls_of_day(
    conn: sqlite3.Connection, day: str, vats_login: str
) -> list[dict[str, Any]]:
    """Звонки менеджера за день вместе с тем, что проверено по карточке."""
    rows = conn.execute(
        """
        SELECT k.*, c.contact_found, c.need_filled,
               c.objects_filled, c.inn_filled, c.task_created,
               c.orders_count, c.deals_count,
               t.call_uid IS NOT NULL AS has_transcript
        FROM calls k
        LEFT JOIN card_checks c ON c.call_uid = k.uid
        LEFT JOIN transcripts t ON t.call_uid = k.uid
        WHERE k.local_date = ? AND k.vats_login = ?
        ORDER BY k.started_at DESC
        """,
        (day, vats_login),
    ).fetchall()
    return [dict(r) for r in rows]


# Фильтры отчёта: имя в адресе → условие SQL. Значение «1» означает «да»,
# «0» — «нет». Пусто — колонка не фильтруется.
REPORT_FLAG_FILTERS: dict[str, str] = {
    "need": "c.need_filled",
    "objects": "c.objects_filled",
    "inn": "c.inn_filled",
    "task": "c.task_created",
    "contact": "c.contact_found",
    "company": "(c.company_name IS NOT NULL AND c.company_name <> '')",
    "orders": "EXISTS (SELECT 1 FROM call_orders o WHERE o.call_uid = k.uid)",
    "transcript": "EXISTS (SELECT 1 FROM transcripts t WHERE t.call_uid = k.uid)",
    # Упущенное в CRM видно только из разбора: его складывает разборщик в
    # analysis_json. Отдельной колонки под это нет — фильтруем по содержимому.
    "missed": (
        "EXISTS (SELECT 1 FROM transcripts t WHERE t.call_uid = k.uid"
        " AND t.analysis_json LIKE '%\"missed\": [{%')"
    ),
}


def report_rows(
    conn: sqlite3.Connection, since: str, until: str,
    vats_login: str | None = None, threshold_sec: int = 15,
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Развёрнутая строка на каждый состоявшийся разговор.

    Дашборд отвечает «сколько и насколько дисциплинированно», а это — «что
    именно произошло»: с кем говорили, что записали в карточку, какую задачу
    поставил, завёл ли заявку, на кого её назначили и чем она кончилась.

    Недозвоны сюда не берём: рассказывать о них нечего, а таблицу они топят.
    """
    filters = filters or {}
    # in_group = 1 — звонки менеджеров прозвона. Чужие звонки в базе тоже есть,
    # их приносит разбор заявок, но в отчёте по прозвону им не место.
    where = ["k.local_date BETWEEN ? AND ?", "k.direction = 'out'",
             "k.in_group = 1", "k.duration_sec >= ?"]
    params: list[Any] = [since, until, threshold_sec]
    if vats_login:
        where.append("k.vats_login = ?")
        params.append(vats_login)

    for name, expression in REPORT_FLAG_FILTERS.items():
        value = filters.get(name)
        if value in (None, ""):
            continue
        # «Нет» должно ловить и NULL: непроверенная карточка — это не «да».
        where.append(expression if str(value) == "1" else f"NOT COALESCE({expression}, 0)")

    if filters.get("min_sec"):
        where.append("k.duration_sec >= ?")
        params.append(int(filters["min_sec"]))

    query = (filters.get("q") or "").strip()
    if query:
        # Условие с поиском добавляется последним, поэтому его четыре значения
        # спокойно идут в хвост списка параметров.
        where.append(
            "(c.contact_name LIKE ? OR c.company_name LIKE ? OR c.need_value LIKE ?"
            " OR k.client_phone LIKE ?)"
        )
        params.extend([f"%{query}%"] * 4)

    sql = f"""
        SELECT k.uid, k.started_at, k.local_date, k.local_hour, k.client_phone,
               k.duration_sec, k.vats_login, m.display_name,
               c.contact_id, c.contact_found, c.contact_name, c.company_name,
               c.need_value, c.need_filled, c.objects_filled, c.inn_filled,
               c.task_created, c.orders_count, c.deals_count, c.checked_at,
               t.text AS transcript_text, t.analysis_json
        FROM calls k
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN card_checks c ON c.call_uid = k.uid
        LEFT JOIN transcripts t ON t.call_uid = k.uid
        WHERE {' AND '.join(where)}
        ORDER BY k.started_at DESC
    """
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return []

    uids = [r["uid"] for r in rows]
    # Заявки и задачи забираем одним запросом на всю таблицу, а не по строке:
    # так отчёт за две недели не превращается в тысячу чтений.
    marks = ",".join("?" * len(uids))
    orders: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute(
        f"""
        SELECT o.*, r.verdict_json FROM call_orders o
        LEFT JOIN order_reports r ON r.order_id = o.order_id
        WHERE o.call_uid IN ({marks}) ORDER BY o.created_at
        """,
        uids,
    ):
        order = dict(row)
        # Короткая причина проигрыша нужна прямо в строке отчёта: владелец
        # смотрит таблицу целиком и не должен проваливаться в каждую заявку,
        # чтобы понять, почему она не дошла до сделки.
        verdict = _parsed_analysis(row["verdict_json"])
        order["verdict"] = verdict
        order["reason"] = (verdict or {}).get("outcome", "")
        orders.setdefault(row["call_uid"], []).append(order)
    tasks: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute(
        f"SELECT * FROM call_tasks WHERE call_uid IN ({marks}) ORDER BY created_at",
        uids,
    ):
        tasks.setdefault(row["call_uid"], []).append(dict(row))

    out = []
    for row in rows:
        item = dict(row)
        item["orders"] = orders.get(row["uid"], [])
        item["orders_made"] = len(item["orders"])
        item["responsibles"] = sorted({o["responsible"] for o in item["orders"] if o["responsible"]})
        item["tasks"] = tasks.get(row["uid"], [])
        item["checked"] = row["checked_at"] is not None
        # Звонки, проверенные до появления отчёта, знают галочки, но не
        # подробности. Пустая колонка у них означает «ещё не дособрано», а не
        # «менеджер не внёс» — путать эти два состояния нельзя.
        item["detailed"] = row["contact_name"] is not None
        item["analysis"] = _parsed_analysis(row["analysis_json"])
        item["missed"] = (item["analysis"] or {}).get("missed") or []
        out.append(item)
    return out


def _parsed_analysis(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def report_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Итоги под таблицей — по тем же строкам, что показаны."""
    orders = [o for r in rows for o in r["orders"]]
    return {
        "calls": len(rows),
        "contacts_found": sum(1 for r in rows if r["contact_found"]),
        "needs": sum(1 for r in rows if r["need_filled"]),
        "companies": sum(1 for r in rows if r["company_name"]),
        "no_details": sum(1 for r in rows if r["checked"] and not r["detailed"]),
        "inn": sum(1 for r in rows if r["inn_filled"]),
        "tasks": sum(1 for r in rows if r["task_created"]),
        "tasks_made": sum(len(r.get("tasks") or []) for r in rows),
        "analyzed": sum(1 for r in rows if r.get("analysis")),
        "with_missed": sum(1 for r in rows if r.get("missed")),
        "missed_items": sum(len(r.get("missed") or []) for r in rows),
        "orders": len(orders),
        "won": sum(1 for o in orders if o["stage_kind"] == "won"),
        "lost": sum(1 for o in orders if o["stage_kind"] == "lost"),
        "in_work": sum(1 for o in orders if o["stage_kind"] not in ("won", "lost")),
        "unchecked": sum(1 for r in rows if not r["checked"]),
    }


def digest_rows(
    conn: sqlite3.Connection, since: str, until: str,
    vats_login: str | None = None, threshold_sec: int = 15,
) -> dict[str, list[dict[str, Any]]]:
    """Выжимка для планёрки — решение владельца 05.10.2026.

    Ничего не разбирает заново: почасовой `analyze_calls.py --group` уже
    посчитал по каждому звонку оценку, упущенное в карточке и непрозвучавшие
    вопросы — здесь это только отбирается и подсвечивается. Источник —
    `report_rows`, те же строки, что в развёрнутом отчёте.

    `underdelivered` — «не дожал»: оценка разговора 1–2 из 5 и при этом
    реально что-то упущено (иначе низкая оценка ни о чём не говорит для
    подсветки — у короткого вежливого отказа тоже может быть оценка 2).

    `talked_no_order` — в разговоре прозвучала техника или потребность, а у
    контакта за всё время ни одной заявки. Самый дешёвый сигнал пропущенного
    лида: не нужно сравнивать время звонка и время заявки, OK от того, что
    заявок с момента звонка не прибавилось.
    """
    rows = report_rows(conn, since, until, vats_login, threshold_sec)
    underdelivered = []
    talked_no_order = []
    for row in rows:
        a = row.get("analysis") or {}
        quality = a.get("call_quality")
        if quality is not None and quality <= 2 and (a.get("missed") or a.get("questions_missed")):
            underdelivered.append(row)
        has_need = bool(a.get("equipment") or a.get("need_stated"))
        if has_need and not (row.get("orders_count") or 0):
            talked_no_order.append(row)
    underdelivered.sort(key=lambda r: (r["analysis"].get("call_quality"), r["started_at"]))
    talked_no_order.sort(key=lambda r: r["started_at"], reverse=True)
    return {"rows": rows, "underdelivered": underdelivered, "talked_no_order": talked_no_order}


def coaching_picks(rows: list[dict[str, Any]], per_manager: int = 5) -> list[dict[str, Any]]:
    """3–5 звонков на менеджера — самые поучительные, для разбора на планёрке.

    «Поучительный» — не просто низкая оценка, а сочетание низкой оценки с
    тем, что реально можно обсудить: упущенное в карточке, незаданные
    вопросы, непредложенная сопутствующая техника. Звонок без единого из
    этих пунктов в подборку не попадёт, даже если оценка невысокая — обсуждать
    было бы нечего.
    """
    def score(row: dict[str, Any]) -> int:
        a = row.get("analysis") or {}
        quality = a.get("call_quality")
        quality_part = (3 - quality) * 2 if quality else 0
        return (quality_part + len(a.get("missed") or [])
                + len(a.get("questions_missed") or []) + len(a.get("upsell_missed") or []))

    scored = sorted((row for row in rows if row.get("analysis")), key=score, reverse=True)
    by_manager: dict[str, dict[str, Any]] = {}
    for row in scored:
        if score(row) <= 0:
            continue
        login = row.get("vats_login") or ""
        bucket = by_manager.setdefault(login, {
            "vats_login": login, "display_name": row.get("display_name") or login, "calls": [],
        })
        if len(bucket["calls"]) < per_manager:
            bucket["calls"].append(row)
    return sorted(by_manager.values(), key=lambda b: b["display_name"] or "")


def call_detail(conn: sqlite3.Connection, uid: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT k.*, m.display_name,
               c.contact_id, c.contact_found, c.need_filled,
               c.objects_filled, c.inn_filled, c.task_created,
               c.orders_count, c.deals_count, c.checked_at,
               t.text AS transcript_text, t.analysis_json
        FROM calls k
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN card_checks c ON c.call_uid = k.uid
        LEFT JOIN transcripts t ON t.call_uid = k.uid
        WHERE k.uid = ?
        """,
        (uid,),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    from app import kpi as _kpi
    data["coach"] = _kpi.call_coach(conn, uid)
    data["analysis"] = _parsed_analysis(data.get("analysis_json"))
    data["missed"] = (data["analysis"] or {}).get("missed") or []
    data["tasks"] = [
        dict(r) for r in conn.execute(
            "SELECT * FROM call_tasks WHERE call_uid = ? ORDER BY created_at", (uid,))
    ]
    data["orders"] = [
        dict(r) for r in conn.execute(
            "SELECT * FROM call_orders WHERE call_uid = ? ORDER BY created_at", (uid,))
    ]
    return data


def inbound_rows(
    conn: sqlite3.Connection, since: str, until: str,
    only_open: bool = True, manager: str | None = None, min_sec: int = 0,
    dept: str = "продажи",
) -> list[dict[str, Any]]:
    """Входящие звонки менеджерам и что из них вышло.

    `only_open` оставляет те, по которым заявки нет и никто не сказал «запроса
    не было» — это и есть список на проверку. Без него виден весь поток,
    включая те звонки, по которым менеджер всё оформил сам.
    """
    where = ["k.direction = 'in'", "k.local_date BETWEEN ? AND ?",
             "k.vats_login IN (SELECT vats_login FROM managers WHERE dept = ? AND active = 1)"]
    params: list[Any] = [since, until, dept]
    if min_sec:
        where.append("k.duration_sec >= ?")
        params.append(min_sec)
    if manager:
        where.append("k.vats_login = ?")
        params.append(manager)
    if only_open:
        where.append("c.call_uid IS NOT NULL AND c.orders_after = 0 AND c.dismissed = 0")

    rows = conn.execute(
        f"""
        SELECT k.uid, k.started_at, k.local_date, k.client_phone, k.duration_sec,
               k.vats_login, k.record_url, m.display_name,
               c.contact_id, c.contact_found, c.contact_name, c.company_name,
               c.orders_after, c.order_names, c.active_names, c.checked_at, c.dismissed,
               t.text IS NOT NULL AS has_transcript, t.analysis_json,
               s.verdict_json, s.is_request, s.approved, s.created_order_id,
               s.verdict AS human_verdict
        FROM calls k
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN inbound_checks c ON c.call_uid = k.uid
        LEFT JOIN transcripts t ON t.call_uid = k.uid
        LEFT JOIN screens s ON s.call_uid = k.uid
        WHERE {' AND '.join(where)}
        ORDER BY k.started_at DESC
        """,
        params,
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["analysis"] = _parsed_analysis(row["analysis_json"])
        item["screen"] = _parsed_analysis(row["verdict_json"])
        item["checked"] = row["checked_at"] is not None
        out.append(item)
    return out


def inbound_totals(
    conn: sqlite3.Connection, since: str, until: str, min_sec: int,
    dept: str = "продажи",
) -> dict[str, int]:
    """Сколько входящих, сколько проверено, по скольким нет заявки."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS all_calls,
               SUM(c.call_uid IS NOT NULL) AS checked,
               SUM(c.orders_after > 0) AS with_order,
               SUM(c.call_uid IS NOT NULL AND c.orders_after = 0 AND c.dismissed = 0) AS open_calls,
               SUM(c.dismissed = 1) AS dismissed
        FROM calls k LEFT JOIN inbound_checks c ON c.call_uid = k.uid
        WHERE k.direction = 'in' AND k.local_date BETWEEN ? AND ? AND k.duration_sec >= ?
          AND k.vats_login IN (SELECT vats_login FROM managers WHERE dept = ? AND active = 1)
        """,
        (since, until, min_sec, dept),
    ).fetchone()
    return {key: (row[key] or 0) for key in row.keys()}


def order_detail(conn: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    """Заявка со всем, что о ней известно: звонок-источник, разбор, разговоры.

    Заявку ведёт не тот, кто её завёл, поэтому сюда попадают и звонки чужих
    менеджеров — их приносит `analyze_orders.py`, отбирая по телефону клиента.
    """
    row = conn.execute(
        """
        SELECT o.*, k.local_date, k.vats_login, k.started_at AS call_started_at,
               k.client_phone, m.display_name,
               c.contact_id, c.contact_name, c.company_name, c.need_value
        FROM call_orders o
        JOIN calls k ON k.uid = o.call_uid
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN card_checks c ON c.call_uid = o.call_uid
        WHERE o.order_id = ?
        ORDER BY o.created_at
        LIMIT 1
        """,
        (order_id,),
    ).fetchone()
    if row is None:
        return None
    order = dict(row)

    report = conn.execute(
        "SELECT * FROM order_reports WHERE order_id = ?", (order_id,)
    ).fetchone()
    order["report"] = dict(report) if report else None
    order["verdict"] = _parsed_analysis(report["verdict_json"]) if report else None

    phone_digits = "".join(ch for ch in (order.get("client_phone") or "") if ch.isdigit())[-10:]
    calls = []
    # Без границы по дате: раньше брали только звонки «после создания заявки»,
    # но первый звонок с клиентом нередко идёт ДО того, как заявка появилась
    # в CRM (ей он и заводится) — такие пропадали из вида. РОП должен видеть
    # всю историю с этим телефоном, не только хвост (владелец, 15.11.2026).
    for call in conn.execute(
        """
        SELECT k.uid, k.started_at, k.direction, k.duration_sec, k.vats_login,
               k.in_group, k.client_phone, m.display_name,
               t.text AS transcript_text, t.analysis_json
        FROM calls k
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN transcripts t ON t.call_uid = k.uid
        ORDER BY k.started_at
        """,
    ):
        digits = "".join(ch for ch in (call["client_phone"] or "") if ch.isdigit())
        if not phone_digits or digits[-10:] != phone_digits:
            continue
        item = dict(call)
        item["has_transcript"] = item["transcript_text"] is not None
        item["analysis"] = _parsed_analysis(call["analysis_json"])
        calls.append(item)
    order["calls"] = calls
    order["comments"] = db_order_comments(conn, order_id)
    return order


def trial_rows(conn: sqlite3.Connection, since: str, until: str,
               показывать: str = "") -> list[dict[str, Any]]:
    """Пробный просев рядом с тем, что система решила в тот день.

    Два ответа на один разговор: боевой из `screens` и пробный из
    `screen_trials`. Смотреть надо на разницу — она показывает, что изменится,
    если довериться новой голове.
    """
    rows = conn.execute(
        """
        SELECT k.uid, k.started_at, k.client_phone, k.duration_sec, k.vats_login,
               m.display_name, c.contact_name, c.active_names,
               t.engine, t.head_text, t.verdict_json AS trial_json,
               t.verdict, t.verdict_note, t.verdict_at,
               s.verdict_json AS live_json, s.is_request AS live_request,
               s.created_order_id
        FROM screen_trials t
        JOIN calls k ON k.uid = t.call_uid
        LEFT JOIN screens s ON s.call_uid = t.call_uid
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN inbound_checks c ON c.call_uid = k.uid
        WHERE k.local_date BETWEEN ? AND ?
        ORDER BY k.started_at DESC
        """,
        (since, until),
    ).fetchall()

    def решение(разбор: dict[str, Any]) -> bool:
        return bool(разбор.get("is_request") and not разбор.get("about_existing"))

    out = []
    for row in rows:
        item = dict(row)
        item["trial"] = _parsed_analysis(row["trial_json"]) or {}
        item["live"] = _parsed_analysis(row["live_json"]) or {}
        item["trial_lead"] = решение(item["trial"])
        item["live_lead"] = bool(row["live_request"])
        item["разошлось"] = item["trial_lead"] != item["live_lead"]
        # По умолчанию показываем только то, где заявка есть хоть с одной
        # стороны. Разговоры, где её нет ни по-старому, ни по-новому, — это
        # 126 из 134 за день, и смотреть в них нечего.
        if показывать in ("", "есть") and not (item["live_lead"] or item["trial_lead"]):
            continue
        if показывать == "разошлось" and not item["разошлось"]:
            continue
        if показывать == "новые" and not (item["trial_lead"] and not item["live_lead"]):
            continue
        if показывать == "пропали" and not (item["live_lead"] and not item["trial_lead"]):
            continue
        if показывать == "нет" and item["verdict"]:
            continue
        if показывать == "пусто" and (item["live_lead"] or item["trial_lead"]):
            continue
        out.append(item)
    return out


def caught_rows(conn: sqlite3.Connection, since: str, until: str,
                verdict: str | None = None) -> list[dict[str, Any]]:
    """Пойманные запросы потока 2 — для прослушивания и разметки.

    Это не рабочий экран, а учебный: владелец слушает разговор, смотрит, что
    из него понял просев, и пишет, в чём тот ошибся. Из пояснений растут
    правила, которым мы учим модель. Заявки отсюда не создаются.
    """
    where = ["k.local_date BETWEEN ? AND ?", "s.is_request = 1"]
    params: list[Any] = [since, until]
    if verdict == "нет":
        where.append("COALESCE(s.verdict, '') = ''")
    elif verdict:
        where.append("s.verdict = ?")
        params.append(verdict)

    rows = conn.execute(
        f"""
        SELECT k.uid, k.started_at, k.client_phone, k.duration_sec, k.vats_login,
               m.display_name, c.contact_name, c.company_name, c.active_names,
               s.head_text, s.verdict_json, s.verdict, s.verdict_note, s.verdict_at,
               s.created_order_id
        FROM screens s
        JOIN calls k ON k.uid = s.call_uid
        LEFT JOIN managers m ON m.vats_login = k.vats_login
        LEFT JOIN inbound_checks c ON c.call_uid = k.uid
        WHERE {' AND '.join(where)}
        ORDER BY k.started_at DESC
        """,
        params,
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["screen"] = _parsed_analysis(row["verdict_json"]) or {}
        out.append(item)
    return out


def orders_of_period(
    conn: sqlite3.Connection, since: str, until: str, kind: str | None = None,
    logins: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Заявки, заведённые по звонкам за период — все, а не только прозвона.

    `logins` — оставить заявки, по звонкам которых работали эти менеджеры
    (решение владельца 09.12.2026: «мои» — Ткачевин, Никитин, Кудрин).

    Раньше здесь стоял отбор `k.in_group = 1`, и страница показывала 18 заявок
    из 159: заявки от входящих звонков — «Пойманная с прослушки» и прочие — на
    неё просто не попадали. Руководителю нужны все: подсветка «нужна помощь»
    без них теряет смысл.
    """
    where = ["k.local_date BETWEEN ? AND ?"]
    params: list[Any] = [since, until]
    if kind == "lost":
        where.append("o.stage_kind = 'lost'")
    elif kind == "open":
        where.append("o.stage_kind NOT IN ('won', 'lost')")
    elif kind == "won":
        where.append("o.stage_kind = 'won'")
    elif kind == "rop":
        where.append("r.needs_rop = 1")
    if logins:
        where.append(f"k.vats_login IN ({','.join('?' * len(logins))})")
        params.extend(logins)
    rows = conn.execute(
        f"""
        SELECT o.*, k.local_date, k.in_group, k.direction, c.contact_name, c.company_name,
               r.calls_count, r.verdict_json, r.kind AS report_kind,
               r.stage_now, r.next_step, r.next_step_due, r.needs_rop,
               r.rop_reason, r.task_id, r.task_at
        FROM call_orders o
        JOIN calls k ON k.uid = o.call_uid
        LEFT JOIN card_checks c ON c.call_uid = o.call_uid
        LEFT JOIN order_reports r ON r.order_id = o.order_id
        WHERE {' AND '.join(where)}
        GROUP BY o.order_id
        ORDER BY o.created_at DESC
        """,
        params,
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["verdict"] = _parsed_analysis(row["verdict_json"])
        out.append(item)
    return out


def period_summary(
    conn: sqlite3.Connection,
    days: int,
    *,
    default_plan: int,
    threshold_sec: int,
    today: str,
) -> list[dict[str, Any]]:
    """Динамика по дням: сколько звонков и дозвонов в каждый из последних дней.

    Считаем только `in_group = 1` — звонки прозвона. Без этого условия в
    строку попадала вся компания (полторы тысячи исходящих в день), а планом
    оставались 120 звонков одного человека: экран показывал 692% выполнения
    там, где план был провален вдвое.

    Набор звонков и план сходятся не идеально: звонки берём по природе
    (`in_group`), а план — по активным сотрудникам. Разойдутся они только
    если человек уволится посреди недели, и это меньшее зло: считать историю
    по сегодняшнему составу значит задним числом стирать чужую работу.
    """
    end = date.fromisoformat(today)
    out: list[dict[str, Any]] = []
    for i in range(days - 1, -1, -1):
        day = (end - timedelta(days=i)).isoformat()
        row = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN duration_sec >= ? THEN 1 ELSE 0 END) AS talked
            FROM calls
            WHERE local_date = ? AND direction = 'out' AND in_group = 1
            """,
            (threshold_sec, day),
        ).fetchone()
        n_managers = len(managers(conn)) or 1
        out.append({
            "day": day,
            "total": row["total"] or 0,
            "talked": row["talked"] or 0,
            "plan": default_plan * n_managers,
        })
    return out


def search_day(conn: sqlite3.Connection, since: str, until: str | None = None,
              *, threshold_sec: int) -> list[dict[str, Any]]:
    """Период менеджера по поиску техники: звонки и правки в карточках.

    Его работу не видно по заявкам — заявки заводят другие. Видно по двум
    вещам: сколько он звонил поставщикам и что после этого поменялось в
    карточках транспорта. Поэтому здесь и то, и другое.

    Без `until` — один день, как и раньше: владелец 05.10.2026 попросил
    смотреть периодами, но ежедневный вид должен остаться прежним.
    """
    until = until or since
    out: list[dict[str, Any]] = []
    for person in managers(conn, dept="поиск"):
        calls = conn.execute(
            """SELECT COUNT(*) total,
                      SUM(CASE WHEN direction = 'out' THEN 1 ELSE 0 END) outgoing,
                      SUM(CASE WHEN direction = 'in' THEN 1 ELSE 0 END) incoming,
                      SUM(CASE WHEN duration_sec >= ? THEN 1 ELSE 0 END) talked
                 FROM calls WHERE local_date BETWEEN ? AND ? AND vats_login = ?""",
            (threshold_sec, since, until, person["vats_login"]),
        ).fetchone()
        # Правки сценариев считаем отдельно: это работа робота, а не человека,
        # и засчитывать её сотруднику нельзя.
        acts = conn.execute(
            """SELECT COUNT(*) total,
                      SUM(CASE WHEN scenario = '' THEN 1 ELSE 0 END) by_hand,
                      COUNT(DISTINCT CASE WHEN scenario = '' AND entity_type = 'Transport'
                                          THEN entity_id END) cards,
                      COUNT(DISTINCT CASE WHEN scenario = '' AND entity_type = 'Transport'
                                          AND action = 'create' THEN entity_id END) added
                 FROM activities WHERE local_date BETWEEN ? AND ? AND vats_login = ?""",
            (since, until, person["vats_login"]),
        ).fetchone()
        out.append({
            "vats_login": person["vats_login"],
            "display_name": person["display_name"],
            "ext": person["ext"],
            "calls": dict(calls) if calls else {},
            "acts": dict(acts) if acts else {},
        })
    return out


def search_feed(conn: sqlite3.Connection, since: str, until: str | None = None,
                vats_login: str | None = None, limit: int = 200,
                dept: str = "поиск") -> list[dict[str, Any]]:
    """Лента правок за период: что именно менял человек, без правок сценариев.

    По умолчанию — только отдел поиска техники. Без этого в ленту попадают
    все, чью работу мы собираем, и экран отдела перестаёт быть про отдел.

    К каждой правке карточки транспорта подмешан её поставщик (`contact_name`,
    `contact_id`) — решение владельца 05.10.2026: до этого строка ленты не
    говорила, чья это карточка, и связь с контактом была не видна вовсе.
    """
    until = until or since
    where = ["a.local_date BETWEEN ? AND ?", "a.scenario = ''", "a.summary <> ''"]
    params: list[Any] = [since, until]
    if vats_login:
        where.append("a.vats_login = ?")
        params.append(vats_login)
    else:
        where.append("a.vats_login IN (SELECT vats_login FROM managers WHERE dept = ?)")
        params.append(dept)
    rows = conn.execute(
        f"""SELECT a.created_at, a.vats_login, a.entity_type, a.entity_id,
                   a.entity_title, a.action, a.summary,
                   t.contact_name, t.contact_id
              FROM activities a
              LEFT JOIN transport_cards t
                     ON a.entity_type = 'Transport' AND t.id = a.entity_id
             WHERE {' AND '.join(where)}
             ORDER BY a.created_at DESC LIMIT ?""",
        params + [limit],
    ).fetchall()
    return [dict(r) for r in rows]


def search_added(conn: sqlite3.Connection, since: str, until: str | None = None,
                 dept: str = "поиск", vats_login: str | None = None) -> dict[str, Any]:
    """Что менеджер поиска ДОБАВИЛ в базу транспорта: новые карточки, по типам техники.

    Владелец 09.12.2026: «хочу видеть, что он занёс». Правки существующих
    карточек — отдельная таблица (`search_by_type`); здесь только созданные
    руками карточки (`action = 'create'`, не сценарий).
    """
    until = until or since
    where = ["a.entity_type = 'Transport'", "a.scenario = ''", "a.action = 'create'",
             "a.local_date BETWEEN ? AND ?"]
    params: list[Any] = [since, until]
    if vats_login:
        where.append("a.vats_login = ?")
        params.append(vats_login)
    else:
        where.append("a.vats_login IN (SELECT vats_login FROM managers WHERE dept = ?)")
        params.append(dept)
    rows = conn.execute(
        f"""SELECT a.vats_login, a.entity_id, a.entity_title, MIN(a.created_at) created_at,
                  m.display_name, t.type_name, t.name AS card_name, t.contact_name, t.contact_id
             FROM activities a
             LEFT JOIN transport_cards t ON t.id = a.entity_id
             LEFT JOIN managers m ON m.vats_login = a.vats_login
            WHERE {' AND '.join(where)}
            GROUP BY a.vats_login, a.entity_id
            ORDER BY created_at DESC""", params).fetchall()
    cards = [dict(r) for r in rows]
    by_type: dict[str, dict[str, Any]] = {}
    for c in cards:
        name = c.get("type_name") or "тип не указан"
        slot = by_type.setdefault(name, {"type_name": name, "count": 0, "suppliers": set()})
        slot["count"] += 1
        if c.get("contact_name"):
            slot["suppliers"].add(c["contact_name"])
    summary = sorted(({"type_name": s["type_name"], "count": s["count"], "suppliers": len(s["suppliers"])}
                      for s in by_type.values()), key=lambda s: -s["count"])
    return {"cards": cards, "summary": summary, "total": len(cards)}


def search_by_type(conn: sqlite3.Connection, since: str, until: str | None = None,
                   dept: str = "поиск", vats_login: str | None = None) -> list[dict[str, Any]]:
    """Что именно каждый менеджер занёс в карточки транспорта, по типам техники.

    Заведена 05.10.2026: владельцу было видно только число карточек, но не
    какую технику они покрывают и у кого — для контроля отдела этого мало.
    Источник — та же лента правок, сверенная с `transport_cards` по id
    карточки: так в придачу видна и связь с поставщиком (`contact_name`).

    Отдаёт плоский список — строка на карточку транспорта, а не дерево
    менеджер→тип→карточки: владелец 05.10.2026 попросил обычную таблицу,
    которую можно смотреть и сортировать глазами, а не читать абзацем.
    """
    until = until or since
    where = ["a.entity_type = 'Transport'", "a.scenario = ''", "a.local_date BETWEEN ? AND ?"]
    params: list[Any] = [since, until]
    if vats_login:
        where.append("a.vats_login = ?")
        params.append(vats_login)
    else:
        where.append("a.vats_login IN (SELECT vats_login FROM managers WHERE dept = ?)")
        params.append(dept)
    rows = conn.execute(
        f"""SELECT a.vats_login, a.entity_id, a.entity_title,
                  MIN(a.created_at) first_edit, MAX(a.created_at) last_edit,
                  COUNT(*) edits, t.type_name, t.contact_name, t.contact_id
             FROM activities a
             LEFT JOIN transport_cards t ON t.id = a.entity_id
            WHERE {' AND '.join(where)}
            GROUP BY a.vats_login, a.entity_id""",
        params,
    ).fetchall()

    who_by_login = {p["vats_login"]: p["display_name"] for p in managers(conn, dept=dept)}
    out = [{
        "vats_login": row["vats_login"] or "",
        "display_name": who_by_login.get(row["vats_login"]) or row["vats_login"] or "",
        "type_name": row["type_name"] or "тип не определён",
        "card_name": row["entity_title"] or row["entity_id"],
        "contact_name": row["contact_name"] or "",
        "contact_id": row["contact_id"] or "",
        "edits": row["edits"],
        "last_edit": row["last_edit"],
    } for row in rows]
    out.sort(key=lambda r: (r["display_name"], r["type_name"], r["card_name"]))
    return out


def _norm(text: str) -> str:
    """Схлопнуть пробелы и неразрывные пробелы — Synergy щедра на них."""
    return re.sub(r"\s+", " ", str(text or "").replace("\xa0", " ")).strip().lower()


def _card_touched_after(conn: sqlite3.Connection, phone10: str | None,
                        vats_login: str | None, started_at: str | None,
                        window_hours: int = 24) -> str:
    """Правили ли карточку этого поставщика после звонка — и что именно.

    Живой подсчёт, а не поле в `search_checks`: карточку могут поправить и
    через час, и на следующий день, а переразбирать звонок ради этого не
    нужно — пересчитывается при каждом открытии экрана, как и сам вердикт.
    """
    if not phone10 or not started_at:
        return ""
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    until = (start + timedelta(hours=window_hours)).isoformat()
    row = conn.execute(
        """SELECT a.summary FROM activities a
             JOIN transport_cards t ON t.id = a.entity_id
            WHERE a.entity_type = 'Transport' AND a.scenario = ''
              AND t.phone10 = ? AND a.vats_login = ?
              AND a.created_at BETWEEN ? AND ?
            ORDER BY a.created_at LIMIT 1""",
        (phone10, vats_login, started_at, until),
    ).fetchone()
    return row["summary"] if row else ""


def heard_checks(conn: sqlite3.Connection, since: str, until: str | None = None,
                 limit: int = 100, vats_login: str | None = None) -> list[dict[str, Any]]:
    """Разговоры поисковика за период: выжимка по каждому.

    Выжимка — решение владельца 05.10.2026: не только что занесено в
    карточку, но и как прошёл сам звонок — представил ли компанию, уточнил
    ли, что есть у поставщика вообще, и поправили ли карточку после.

    Порядок намеренный: сначала то, где есть работа для человека — техника
    не занесена или поставщик сказал «есть ещё». Разговоры, где ничего не
    прозвучало, идут в конец: их большинство, и если ставить их подряд,
    до полезного никто не долистает.

    `vats_login` — для личной страницы менеджера (05.10.2026): без него
    фильтр по человеку приходилось бы делать в шаблоне, где легко забыть
    применить его к какой-нибудь из таблиц.
    """
    until = until or since
    where = ["c.local_date BETWEEN ? AND ?"]
    params: list[Any] = [since, until]
    if vats_login:
        where.append("c.vats_login = ?")
        params.append(vats_login)
    order = {"missing": 0, "ask_more": 1, "no_cards": 2, "all_saved": 3, "unclear": 4}
    rows = []
    for row in conn.execute(
        f"""SELECT c.*, k.started_at, k.duration_sec, k.client_phone, t.contact_id
             FROM search_checks c JOIN calls k ON k.uid = c.call_uid
             LEFT JOIN (SELECT phone10, MIN(contact_id) contact_id FROM transport_cards
                         WHERE phone10 <> '' AND contact_id <> '' GROUP BY phone10) t
                    ON t.phone10 = c.phone10
            WHERE {' AND '.join(where)} ORDER BY k.started_at DESC""",
        params):
        item = dict(row)
        item["offered"] = json.loads(item.get("offered") or "[]")
        item["known"] = json.loads(item.get("known") or "[]")
        item["missing"] = json.loads(item.get("missing") or "[]")
        item["label"] = VERDICT_LABEL.get(item.get("verdict"), item.get("verdict"))
        rows.append(item)
    rows.sort(key=lambda item: (order.get(item.get("verdict"), 9),
                                item.get("started_at") or ""), reverse=False)
    rows = rows[:limit]
    # Дорогой поиск по правкам — только для строк, которые уйдут на экран:
    # раньше он шёл для каждой из тысяч (53 с на странице, 09.12.2026).
    for item in rows:
        item["card_touched"] = _card_touched_after(
            conn, item.get("phone10"), item.get("vats_login"), item.get("started_at"))
    return rows


def heard_summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Итог по периоду: сколько разговоров разобрано и сколько из них с работой."""
    return {
        "всего": len(rows),
        "не занесено": sum(1 for r in rows if r.get("verdict") == "missing"),
        "спросить ещё": sum(1 for r in rows if r.get("verdict") == "ask_more"),
        "всё занесено": sum(1 for r in rows if r.get("verdict") == "all_saved"),
        "нет в базе": sum(1 for r in rows if r.get("verdict") == "no_cards"),
        "представил компанию": sum(1 for r in rows if r.get("presented")),
        "уточнил ещё технику": sum(1 for r in rows if r.get("clarified")),
        "карточка поправлена после": sum(1 for r in rows if r.get("card_touched")),
        # Разобраны до того, как в check_call появились эти два поля —
        # не «нет», а «не спрашивали». Без этой строки ноль по ним читается
        # как провал, хотя на деле это просто старые звонки.
        "не проверено (старый разбор)": sum(1 for r in rows if r.get("presented") is None),
    }


def heard_problems(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Подсветка проблемных мест — для личной страницы менеджера.

    Заведена 05.10.2026 по требованию владельца: менеджер должен сам видеть,
    что у него ещё недоделано, а не искать это по таблице со всеми звонками.

    `unresolved` — самое важное: разговоры, где поставщик назвал технику или
    сказал «есть ещё», а карточку после звонка никто не поправил. Это не
    вчерашний упрёк, а то, что можно пойти и исправить прямо сейчас.
    """
    unresolved = [r for r in rows
                  if r.get("verdict") in ("missing", "ask_more") and not r.get("card_touched")]
    # Знаменатель — не все разговоры, а только те, где пункт применим (был
    # предметный разговор о технике) И разбирался уже с этими полями.
    # `presented is None` — звонок разобран до 05.10.2026, когда этих полей
    # в разборе ещё не было: там не «нет», а «не спрашивали вовсе», и считать
    # это промахом менеджера нечестно. `""` — честный результат: разбирали,
    # не нашли. Разница держится на типе значения, поэтому `is not None`,
    # а не `or ""` — иначе отличить их в Python одинаково нельзя.
    applicable = [r for r in rows if r.get("asked_type") and r.get("presented") is not None]
    not_reviewed = [r for r in rows if r.get("asked_type") and r.get("presented") is None]
    no_presented = [r for r in applicable if not r.get("presented")]
    no_clarified = [r for r in applicable if not r.get("clarified")]
    return {
        "unresolved": unresolved,
        "not_reviewed": len(not_reviewed),
        "no_presented": no_presented,
        "no_clarified": no_clarified,
        "no_presented_share": f"{len(no_presented)} из {len(applicable)}" if applicable else "0 из 0",
        "no_clarified_share": f"{len(no_clarified)} из {len(applicable)}" if applicable else "0 из 0",
    }


def search_cold_suppliers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Поставщики, которых ещё ни разу не прозванивали — пул для плана обзвона.

    Заведена 05.10.2026 по заявке владельца: план на 120 звонков в день,
    без уже отработанных. «Отработан» — хотя бы у одной его карточки
    транспорта стоит статус: статус ставится только по итогам разговора
    (человеком или сценарием), и пустой статус у ВСЕХ карточек разом значит
    «с этим поставщиком вообще ещё не говорили». Один поставщик — один
    телефон, не карточка: звонок один, а техники на нём может быть десятки
    видов, цель звонка — узнать про всё сразу.

    Список живой: это не выгрузка на сегодня, а весь оставшийся пул. Как
    только менеджер проставит статус в CRM, при следующем открытии страницы
    поставщик из списка пропадёт сам — делить его на дни руками не нужно.
    """
    rows = conn.execute(
        """SELECT phone10, MIN(contact_id) contact_id,
                  GROUP_CONCAT(DISTINCT contact_name) contact_names,
                  GROUP_CONCAT(DISTINCT type_name) type_names,
                  COUNT(*) cards
             FROM transport_cards WHERE phone10 <> ''
            GROUP BY phone10
           HAVING SUM(CASE WHEN status <> '' THEN 1 ELSE 0 END) = 0
            ORDER BY contact_names"""
    ).fetchall()
    out = []
    for row in rows:
        name = next((n for n in (row["contact_names"] or "").split(",") if n), "")
        types = sorted({t for t in (row["type_names"] or "").split(",") if t})
        p = row["phone10"] or ""
        phone_pretty = f"+7 {p[:3]} {p[3:6]}-{p[6:8]}-{p[8:]}" if len(p) == 10 else p
        out.append({
            "phone10": p,
            "contact_id": row["contact_id"] or "",
            "contact_name": name,
            "phone_pretty": phone_pretty,
            "types": types,
            "cards": row["cards"],
        })
    return out


def search_tasks(conn: sqlite3.Connection, days: int = 14) -> list[dict[str, Any]]:
    """Заявки в подборе и сколько по ним сделано — приблизительно.

    **Связь приблизительная, и это осознанный выбор владельца.** Точной в
    данных нет: карточка транспорта связана с поставщиком, а не с заявкой.
    Поэтому считаем по совпадению типа техники и времени: с момента передачи
    заявки в подбор смотрим, какие карточки этого типа трогал подборщик.

    Отсюда и границы применимости: если он ведёт две заявки на один тип
    техники разом, работа разделится между ними неверно — одни и те же
    карточки засчитаются обеим. Цифра годится как «сколько шевелений было по
    заявке», а не как отчёт по каждому звонку.
    """
    tasks = conn.execute(
        """SELECT order_id, entered_at, local_date, title, equipment
             FROM search_tasks WHERE local_date >= date('now', ?)
            ORDER BY entered_at DESC""",
        (f"-{days} day",),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for task in tasks:
        kinds = [_norm(k) for k in str(task["equipment"] or "").split(";") if _norm(k)]
        rows = conn.execute(
            """SELECT entity_id, entity_title, created_at, vats_login
                 FROM activities
                WHERE entity_type = 'Transport' AND scenario = ''
                  AND created_at >= ?
                  AND vats_login IN (SELECT vats_login FROM managers WHERE dept = 'поиск')""",
            (task["entered_at"],),
        ).fetchall()
        # Название карточки начинается с типа техники: «Автокран  -  -  -».
        # Этого хватает, чтобы отличить подбор крана от подбора самосвала.
        cards = {
            r["entity_id"] for r in rows
            if kinds and any(_norm(r["entity_title"]).startswith(k) for k in kinds)
        }
        out.append({
            "order_id": task["order_id"],
            "entered_at": task["entered_at"],
            "title": task["title"],
            "equipment": task["equipment"],
            # Без типа техники сопоставлять не с чем. Это надо говорить прямо:
            # иначе строка с нулями читается как «подборщик не работал», хотя
            # на самом деле не заполнена карточка заявки.
            "no_equipment": not kinds,
            "cards": len(cards),
            "touched": sum(
                1 for r in rows
                if kinds and any(_norm(r["entity_title"]).startswith(k) for k in kinds)
            ),
        })
    return out


def openai_spend(data_dir: str, day: str | None = None) -> dict[str, Any]:
    """Расход на модель за день: сколько и на что.

    Считаем сами, потому что OpenAI отдаёт расход только по админскому ключу,
    а рабочий его не видит. Один раз вопрос «почему кончился бюджет» пришлось
    выяснять раскопками по логам — больше не придётся.
    """
    from pathlib import Path

    path = Path(data_dir) / "openai_usage.jsonl"
    out: dict[str, Any] = {"day": day, "usd": 0.0, "calls": 0, "by_kind": {}}
    if not path.exists():
        return out
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if day and not str(row.get("at", "")).startswith(day):
            continue
        kind = row.get("kind") or "прочее"
        slot = out["by_kind"].setdefault(kind, {"calls": 0, "usd": 0.0})
        slot["calls"] += 1
        slot["usd"] += float(row.get("usd") or 0.0)
        out["calls"] += 1
        out["usd"] += float(row.get("usd") or 0.0)
    out["usd"] = round(out["usd"], 2)
    for slot in out["by_kind"].values():
        slot["usd"] = round(slot["usd"], 3)
    return out


def openai_balance(data_dir: str, topup_usd: float, topup_at: str | None) -> dict[str, Any]:
    """Остаток на счёте модели: сколько положили минус наш расход.

    Баланс OpenAI отдаёт только админскому ключу, рабочий его не видит —
    один раз деньги кончились посреди рабочего дня, и конвейер встал молча.
    Поэтому считаем сами: владелец говорит сумму пополнения, мы вычитаем то,
    что записал наш учёт.

    Цифра приблизительная по одной причине: если кто-то тратит тот же ключ
    мимо нас, мы этого не увидим. Зато она есть и обновляется сама.
    """
    from pathlib import Path

    out: dict[str, Any] = {"topup": topup_usd, "since": topup_at, "spent": 0.0,
                           "left": topup_usd, "per_day": 0.0, "days_left": None}
    if not topup_usd or not topup_at:
        return out
    path = Path(data_dir) / "openai_usage.jsonl"
    if not path.exists():
        return out
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out

    days: set[str] = set()
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        day = str(row.get("at", ""))[:10]
        if not day or day < topup_at:
            continue
        days.add(day)
        out["spent"] += float(row.get("usd") or 0.0)

    out["spent"] = round(out["spent"], 2)
    out["left"] = round(topup_usd - out["spent"], 2)
    if days:
        out["per_day"] = round(out["spent"] / len(days), 2)
        if out["per_day"] > 0:
            out["days_left"] = int(out["left"] / out["per_day"])
    return out


def messenger_sends_overview(conn: sqlite3.Connection, today: str) -> list[dict[str, Any]]:
    """Все менеджеры, по которым есть хоть один разбор переписки — не только
    отдел прозвона: рассылку в мессенджерах ведут и продажники (см.
    messenger_sends_by_day). Поэтому имя берём прямым JOIN с managers, а не
    через managers() — та фильтрует по dept='прозвон' и Ткачевина потеряет.
    """
    logins = [r["manager_login"] for r in conn.execute(
        "SELECT DISTINCT manager_login FROM messenger_file_sends"
    ).fetchall()]
    out = []
    for login in logins:
        name_row = conn.execute(
            "SELECT display_name FROM managers WHERE vats_login = ?", (login,)
        ).fetchone()
        totals = {"telegram": 0, "max": 0}
        for r in conn.execute(
            "SELECT platform, COUNT(*) AS n FROM messenger_file_sends "
            "WHERE manager_login = ? GROUP BY platform", (login,),
        ).fetchall():
            totals[r["platform"]] = r["n"]
        today_totals = {"telegram": 0, "max": 0}
        for r in conn.execute(
            "SELECT platform, COUNT(*) AS n FROM messenger_file_sends "
            "WHERE manager_login = ? AND sent_date = ? GROUP BY platform",
            (login, today),
        ).fetchall():
            today_totals[r["platform"]] = r["n"]
        last_date = conn.execute(
            "SELECT MAX(sent_date) FROM messenger_file_sends WHERE manager_login = ?", (login,)
        ).fetchone()[0]
        out.append({
            "vats_login": login,
            "display_name": name_row["display_name"] if name_row else login,
            "telegram_total": totals["telegram"], "max_total": totals["max"],
            "total": totals["telegram"] + totals["max"],
            "today_total": today_totals["telegram"] + today_totals["max"],
            "last_date": last_date,
        })
    out.sort(key=lambda r: r["total"], reverse=True)
    return out


def messenger_sends_by_day(
    conn: sqlite3.Connection, manager_login: str,
    since: str | None = None, until: str | None = None,
) -> dict[str, Any]:
    """Отправки файла по дням — отдельно Telegram и MAX, по одному менеджеру.

    `since`/`until` — тот же приём, что в /report: без них отдаёт весь
    период, что есть в разборе (данные растянуты на месяцы, «только сегодня»
    почти всегда было бы пусто). `available_first`/`available_last» — границы
    ВСЕХ данных по менеджеру независимо от фильтра — по ним строится шапка
    «данные доступны с ... по ...» и дефолт для формы.

    Данные не из нашего звонкового конвейера, а из разового разбора личной
    переписки (см. scripts/import_messenger_sends_tkachevin.py, 12.10.2026) —
    этой таблице нечего сверять с живым потоком, здесь просто то, что
    разобрали. Получатели по имени не уникальны (разные люди с одинаковым
    именем в один день — обычное дело), поэтому считаем **отправки**, не
    «разных людей».
    """
    bounds = conn.execute(
        "SELECT MIN(sent_date), MAX(sent_date), MAX(collected_at) "
        "FROM messenger_file_sends WHERE manager_login = ?",
        (manager_login,),
    ).fetchone()
    available_first, available_last, collected_at = bounds[0], bounds[1], bounds[2]

    since = since or available_first
    until = until or available_last

    rows = conn.execute(
        """SELECT platform, sent_date, COUNT(*) AS n
             FROM messenger_file_sends
            WHERE manager_login = ? AND sent_date BETWEEN ? AND ?
            GROUP BY platform, sent_date
            ORDER BY sent_date DESC""",
        (manager_login, since or "0000-00-00", until or "9999-99-99"),
    ).fetchall()

    by_date: dict[str, dict[str, int]] = {}
    totals = {"telegram": 0, "max": 0}
    for r in rows:
        day = r["sent_date"]
        by_date.setdefault(day, {"telegram": 0, "max": 0})
        by_date[day][r["platform"]] = r["n"]
        totals[r["platform"]] = totals.get(r["platform"], 0) + r["n"]

    days = sorted(by_date, reverse=True)
    return {
        "days": [{"date": d, "telegram": by_date[d]["telegram"], "max": by_date[d]["max"],
                  "total": by_date[d]["telegram"] + by_date[d]["max"]} for d in days],
        "totals": totals,
        "grand_total": totals.get("telegram", 0) + totals.get("max", 0),
        "since": since,
        "until": until,
        "available_first": available_first,
        "available_last": available_last,
        "collected_at": collected_at,
    }


# --- Поиск техники менеджерами продаж (15.11.2026) --------------------------

def _json_list(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def sales_search_rows(conn: sqlite3.Connection, since: str, until: str,
                      dept: str) -> list[dict[str, Any]]:
    """Исходящие менеджеров продаж исполнителям, где менеджер искал технику.

    Звонок, на котором менеджер технику не спрашивал (клиенту, не по делу),
    сюда не попадает: у него нет ни `asked_type`, ни названной поставщиком техники.
    """
    rows = conn.execute(
        """
        SELECT s.call_uid, s.local_date, s.vats_login, s.phone10, s.contact_name,
               s.asked_type, s.offered, s.verdict, s.prices_json, s.busy_json,
               s.order_id, s.order_equipment, k.started_at, k.duration_sec,
               m.display_name, o.number AS order_number,
               l.confidence AS link_confidence, l.source AS link_source,
               l.order_id AS link_order_id, l.written_at AS link_written_at
          FROM search_checks s
          JOIN calls k ON k.uid = s.call_uid
          JOIN managers m ON m.vats_login = s.vats_login AND m.dept = ?
          LEFT JOIN order_index o ON o.order_id = s.order_id
          LEFT JOIN call_order_links l ON l.call_uid = s.call_uid
         WHERE s.local_date BETWEEN ? AND ?
           AND (s.asked_type <> '' OR (s.offered IS NOT NULL AND s.offered NOT IN ('', '[]')))
         ORDER BY k.started_at DESC
        """,
        (dept, since, until),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["has"] = _json_list(row["offered"])
        item["prices"] = _json_list(row["prices_json"])
        item["busy"] = _json_list(row["busy_json"])
        item["helper_order_id"] = row["link_order_id"] if row["link_source"] == "helper" else None
        out.append(item)
    return out


def sales_search_by_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """По заявке: сколько звонков, у скольких поставщиков, какие цены и даты.

    Заявка — наша привязка (`order_id`), а если её нет, то привязка помощника.
    Без заявки звонки собраны в одну группу в конце.
    """
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row["order_id"] or row["helper_order_id"] or ""
        group = groups.setdefault(key, {
            "order_id": key, "order_number": row["order_number"],
            "equipment": row["order_equipment"] or row["asked_type"], "manager": row["display_name"],
            "calls": [], "phones": set(), "prices": [], "busy": [], "busy_no_date": 0,
            "last_at": "",
        })
        group["calls"].append(row)
        group["phones"].add(row["phone10"])
        group["last_at"] = max(group["last_at"], row["started_at"] or "")
        for p in row["prices"]:
            group["prices"].append({**p, "contact": row["contact_name"] or row["phone10"]})
        for b in row["busy"]:
            if b.get("state") != "занята":
                continue
            asked = bool(b.get("manager_asked")) or bool(b.get("free_from"))
            group["busy"].append({**b, "contact": row["contact_name"] or row["phone10"]})
            if not asked:
                group["busy_no_date"] += 1
    result = []
    for group in groups.values():
        group["suppliers"] = len(group.pop("phones"))
        result.append(group)
    result.sort(key=lambda g: g["last_at"], reverse=True)
    result.sort(key=lambda g: g["order_id"] == "")  # «без заявки» — в конец, порядок сохраняется
    return result


def sales_search_by_manager(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """По менеджеру: звонков на поиск, из них с заявкой, и дисциплина по занятой технике."""
    people: dict[str, dict[str, Any]] = {}
    for row in rows:
        person = people.setdefault(row["vats_login"], {
            "display_name": row["display_name"], "calls": 0, "with_order": 0,
            "busy": 0, "busy_no_date": 0, "priced": 0})
        person["calls"] += 1
        person["with_order"] += int(bool(row["order_id"] or row["helper_order_id"]))
        person["priced"] += int(bool(row["prices"]))
        for b in row["busy"]:
            if b.get("state") != "занята":
                continue
            person["busy"] += 1
            if not (b.get("manager_asked") or b.get("free_from")):
                person["busy_no_date"] += 1
    return sorted(people.values(), key=lambda p: -p["calls"])


def ai_transport_rows(conn: sqlite3.Connection, since: str, until: str) -> list[dict[str, Any]]:
    """Что ИИ предложил или добавил в базу «Транспорт» за период."""
    return [dict(r) for r in conn.execute(
        """
        SELECT a.*, k.started_at, m.display_name,
               (SELECT contact_name FROM transport_cards t WHERE t.phone10 = a.phone10
                 AND t.contact_name <> '' LIMIT 1) AS contact_name
          FROM ai_transport_adds a
          LEFT JOIN calls k ON k.uid = a.call_uid
          LEFT JOIN managers m ON m.vats_login = k.vats_login
         WHERE substr(a.created_at, 1, 10) BETWEEN ? AND ?
         ORDER BY a.id DESC LIMIT 300
        """, (since, until))]


def link_comparison(conn: sqlite3.Connection, since: str) -> dict[str, int]:
    """Наша привязка звонков к заявкам против той, что проставил помощник.

    Эталон — связи помощника (`source='helper'`, поле звонка custom-11360). Наш
    выбор лежит в `search_checks.order_id`.
    """
    rows = conn.execute(
        """
        SELECT l.order_id AS helper_order, s.order_id AS ai_order
          FROM call_order_links l LEFT JOIN search_checks s ON s.call_uid = l.call_uid
         WHERE l.source = 'helper' AND substr(l.created_at, 1, 10) >= ?
        """, (since,)).fetchall()
    total = len(rows)
    same = sum(1 for r in rows if r["ai_order"] and r["ai_order"] == r["helper_order"])
    other = sum(1 for r in rows if r["ai_order"] and r["ai_order"] != r["helper_order"])
    return {"helper": total, "same": same, "other": other, "no_ai": total - same - other}
