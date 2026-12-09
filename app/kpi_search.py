"""Показатели менеджера по базе поставщиков (поиск техники): Никитин.

Его задача — не вернуть клиента, а держать базу исполнителей живой: каждый новый контакт получает презентацию
компании и вопрос «что ещё есть в парке», вся названная техника попадает в CRM, а у занятой технике
проставляется дата освобождения. Всё считается из того, что уже есть в базе (search_checks, calls, transport_cards);
Synergy не трогаем.
"""
from __future__ import annotations

import json
import sqlite3

from app.kpi import NOT_TWIN

METRICS = {
    "s_talk": "Разговоры", "s_first": "Первые разговоры с контактом",
    "s_first_nopres": "Первый разговор — компанию не представил", "s_first_nopark": "Первый разговор — не спросил, что ещё есть в парке",
    "s_repeat4": "Контакты, которым звонил 4 раза и больше", "s_missing": "Техника названа, а в CRM её нет",
    "s_busy": "Техника занята", "s_busy_nodate": "Техника занята — дата освобождения не выяснена",
}


def _p10(col: str) -> str:
    return f"substr(replace({col},'+',''),-10)"


def _talk_calls(conn, login: str, since: str, until: str, talk_sec: int) -> list[sqlite3.Row]:
    return conn.execute(
        f"select k.uid, k.local_date, k.local_hour, k.started_at, k.client_phone, coalesce(k.duration_sec,0) dur, {_p10('k.client_phone')} p, "
        "m.display_name name from calls k left join managers m on m.vats_login=k.vats_login "
        "where k.vats_login=? and k.direction='out' and k.is_demo=0 and coalesce(k.duration_sec,0)>=? and k.local_date between ? and ? and "
        + NOT_TWIN.format(a="k") + " order by k.local_date, k.started_at", (login, talk_sec, since, until)).fetchall()


def first_contact_uids(conn, calls: list[sqlite3.Row], talk_sec: int) -> set[str]:
    """Звонки, которыми менеджер впервые поговорил с контактом (раньше с ним в нашей базе не говорил никто).

    Одним проходом по таблице: самый ранний разговор по каждому номеру (дата + час), без запроса на каждый звонок."""
    earliest = {r[0]: r[1] for r in conn.execute(
        f"select {_p10('client_phone')} p, min(local_date || printf('%02d', coalesce(local_hour,0))) from calls "
        "where coalesce(duration_sec,0)>=? and is_demo=0 group by p", (talk_sec,))}
    first: dict[str, str] = {}
    for r in calls:
        if r["p"] in first:
            continue
        if earliest.get(r["p"]) == f"{r['local_date']}{int(r['local_hour'] or 0):02d}":
            first[r["p"]] = r["uid"]
    return set(first.values())


def _checks(conn, login: str, since: str, until: str) -> dict[str, sqlite3.Row]:
    return {r["call_uid"]: r for r in conn.execute(
        "select * from search_checks where vats_login=? and local_date between ? and ? and is_demo=0", (login, since, until))}


def _busy(row) -> list[dict]:
    try:
        return [b for b in json.loads(row["busy_json"] or "[]") if isinstance(b, dict)]
    except (TypeError, ValueError):
        return []


def select(conn, login: str, since: str, until: str, metric: str, talk_sec: int = 15) -> list[dict]:
    """Звонки за цифрой (тот же отбор, что в build)."""
    calls = _talk_calls(conn, login, since, until, talk_sec)
    checks = _checks(conn, login, since, until)
    first = first_contact_uids(conn, calls, talk_sec)
    cnt: dict[str, int] = {}
    for r in calls:
        cnt[r["p"]] = cnt.get(r["p"], 0) + 1
    out = []
    seen4: set[str] = set()
    for r in calls:
        ch = checks.get(r["uid"])
        note = ""
        keep = False
        if metric == "s_talk":
            keep = True
        elif metric == "s_first":
            keep = r["uid"] in first
        elif metric in ("s_first_nopres", "s_first_nopark"):
            if r["uid"] in first and ch is not None and (ch["asked_type"] or ch["offered"] not in (None, "", "[]")):
                keep = not (ch["presented"] if metric == "s_first_nopres" else ch["clarified"])
        elif metric == "s_repeat4":
            if cnt[r["p"]] >= 4 and r["p"] not in seen4:
                seen4.add(r["p"]); keep = True; note = f"разговоров с этим контактом за период: {cnt[r['p']]}"
        elif metric == "s_missing":
            keep = bool(ch and ch["verdict"] in ("missing", "no_cards"))
            if keep:
                note = {"missing": "названного типа нет среди его карточек", "no_cards": "у исполнителя вообще нет карточек"}[ch["verdict"]]
        elif metric in ("s_busy", "s_busy_nodate"):
            bs = [b for b in (_busy(ch) if ch else []) if b.get("state") == "занята"]
            if bs:
                keep = metric == "s_busy" or any(not b.get("free_from") for b in bs)
                note = "; ".join(f"{b.get('type')}: {b.get('free_from') or 'дата не названа'}" for b in bs)
        if keep:
            out.append({"uid": r["uid"], "name": r["name"], "started_at": r["started_at"], "client_phone": r["client_phone"],
                        "dur": r["dur"], "note": note, "phone10": r["p"], "contact": ch["contact_name"] if ch else "",
                        "asked": ch["asked_type"] if ch else ""})
    return out


def build(conn, login: str, since: str, until: str, talk_sec: int = 15) -> dict:
    from app import kpi
    base = kpi.build(conn, login, since, until, talk_sec)["total"]
    calls = _talk_calls(conn, login, since, until, talk_sec)
    uids = {r["uid"] for r in calls}
    checks = {u: ch for u, ch in _checks(conn, login, since, until).items() if u in uids}   # те же звонки, что в списках за цифрами
    first = first_contact_uids(conn, calls, talk_sec)
    cnt: dict[str, int] = {}
    for r in calls:
        cnt[r["p"]] = cnt.get(r["p"], 0) + 1
    contacts = len(cnt)
    f = {"first": len(first), "judged": 0, "presented": 0, "park": 0}
    for u in first:
        ch = checks.get(u)
        if ch is not None and (ch["asked_type"] or ch["offered"] not in (None, "", "[]")):
            f["judged"] += 1; f["presented"] += bool(ch["presented"]); f["park"] += bool(ch["clarified"])
    busy = nodate = asked = 0
    for ch in checks.values():
        for b in _busy(ch):
            if b.get("state") == "занята":
                busy += 1; nodate += not b.get("free_from"); asked += bool(b.get("manager_asked"))
    missing = sum(1 for ch in checks.values() if ch["verdict"] in ("missing", "no_cards"))
    added = conn.execute(
        "select substr(created_at,1,10) d, count(*) n from transport_cards where responsible_id=(select synergy_user from managers where vats_login=?) "
        "and substr(created_at,1,10) between ? and ? group by 1 order by 1", (login, since, until)).fetchall()
    proposed = sum(1 for r in conn.execute("select call_uid from ai_transport_adds") if r[0] in checks)
    cm = kpi.coach_for_login(conn, login)
    outcomes = {k: 0 for k in kpi.OUTCOMES}; skill = {k: [0.0, 0] for k, _ in kpi.SEARCH_SKILLS}
    rated = lost = 0
    days: dict[str, dict] = {}
    for r in calls:
        d = days.setdefault(r["local_date"], {"date": r["local_date"], "talk": 0, "rated": 0, "lost": 0})
        d["talk"] += 1
        j = cm.get(r["uid"])
        if not j or not j.get("relevant"):
            continue
        rated += 1; d["rated"] += 1
        lost += bool(j.get("lost_chance")); d["lost"] += bool(j.get("lost_chance"))
        if j.get("outcome") in outcomes:
            outcomes[j["outcome"]] += 1
        for k, v in (j.get("skills") or {}).items():
            if k in skill and isinstance(v, (int, float)):
                skill[k][0] += v; skill[k][1] += 1
    skills = [{"key": k, "name": n, "avg": round(skill[k][0] / skill[k][1], 2) if skill[k][1] else None, "n": skill[k][1]}
              for k, n in kpi.SEARCH_SKILLS]
    for d in days.values():
        d["out"] = conn.execute("select count(*) from calls k where k.vats_login=? and k.direction='out' and k.is_demo=0 and k.local_date=? and "
                                + NOT_TWIN.format(a="k"), (login, d["date"])).fetchone()[0]
    return {
        "rated": rated, "lost": lost, "outcomes": outcomes, "skills": skills,
        "days": sorted(days.values(), key=lambda x: x["date"], reverse=True),
        "base": base, "contacts": contacts,
        "freq": {"one": sum(1 for v in cnt.values() if v == 1), "few": sum(1 for v in cnt.values() if 2 <= v <= 3),
                 "many": sum(1 for v in cnt.values() if v >= 4), "max": max(cnt.values()) if cnt else 0},
        "first": f, "busy": {"n": busy, "nodate": nodate, "asked": asked},
        "missing": missing, "added_total": sum(r["n"] for r in added), "added_days": [dict(r) for r in added], "proposed": proposed,
        "checked": len(checks),
    }
