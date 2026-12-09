"""Показатели менеджера тёплого прозвона (старые клиенты) — только из того, что уже есть в базе.

Четыре слоя: работа (звонки, разговоры), качество (оценки навыков из разбора),
договорённости (дата следующего шага, исходы), запись в карточку (потребность, объекты).
Результат в деньгах (заявки/сделки по портфелю) сюда не входит — ждёт списка портфеля.
Ничего не пишет, только читает.
"""
from __future__ import annotations

import json
import sqlite3

SKILLS = [("intro", "Представился"), ("history", "Помнил историю клиента"), ("need", "Выяснил потребность"),
          ("objects", "Узнал объекты"), ("decision", "Выяснил, кто решает"), ("price", "Назвал цену"),
          ("upsell", "Предложил ещё"), ("objection", "Отработал возражение"),
          ("next_step", "Договорился о следующем шаге"), ("tone", "Тон")]
OUTCOMES = ["договорились", "перезвон назначен", "не решено", "отказ", "не по делу"]


def _pct(a: int, b: int):
    return round(100 * a / b) if b else None


def build(conn: sqlite3.Connection, login: str, since: str, until: str, talk_sec: int = 20) -> dict:
    days: dict[str, dict] = {}

    def day(d):
        return days.setdefault(d, {"date": d, "out": 0, "talk": 0, "phones": set(), "minutes": 0.0, "rated": 0,
                                   "next": 0, "lost": 0, "need": 0, "objects": 0, "cards": 0})

    for r in conn.execute(
        "select local_date d, client_phone p, coalesce(duration_sec,0) s from calls "
        "where vats_login=? and direction='out' and is_demo=0 and local_date between ? and ?",
            (login, since, until)):
        x = day(r["d"]); x["out"] += 1
        if r["s"] >= talk_sec:
            x["talk"] += 1; x["minutes"] += r["s"] / 60; x["phones"].add(r["p"])

    outcomes = {k: 0 for k in OUTCOMES}
    skill_sum = {k: [0.0, 0] for k, _ in SKILLS}
    for r in conn.execute("select local_date d, result_json j from coach_calls where vats_login=? and local_date between ? and ?",
                          (login, since, until)):
        try:
            j = json.loads(r["j"])
        except (TypeError, ValueError):
            continue
        if not j.get("relevant"):
            continue
        x = day(r["d"]); x["rated"] += 1
        x["next"] += bool(j.get("next_date")); x["lost"] += bool(j.get("lost_chance"))
        if j.get("outcome") in outcomes:
            outcomes[j["outcome"]] += 1
        for k, v in (j.get("skills") or {}).items():
            if k in skill_sum and isinstance(v, (int, float)):
                skill_sum[k][0] += v; skill_sum[k][1] += 1

    for r in conn.execute(
        "select k.local_date d, s.need_filled n, s.objects_filled o from card_checks s join calls k on k.uid=s.call_uid "
        "where k.vats_login=? and k.direction='out' and k.is_demo=0 and coalesce(k.duration_sec,0)>=? and k.local_date between ? and ?",
            (login, talk_sec, since, until)):
        x = day(r["d"]); x["cards"] += 1; x["need"] += bool(r["n"]); x["objects"] += bool(r["o"])

    rows = []
    for d in sorted(days, reverse=True):
        x = days[d]; x["clients"] = len(x.pop("phones")); x["minutes"] = round(x["minutes"])
        rows.append(x)
    t = {k: sum(r[k] for r in rows) for k in ("out", "talk", "minutes", "rated", "next", "lost", "need", "objects", "cards")}
    t["clients"] = conn.execute(
        "select count(distinct client_phone) from calls where vats_login=? and direction='out' and is_demo=0 "
        "and coalesce(duration_sec,0)>=? and local_date between ? and ?", (login, talk_sec, since, until)).fetchone()[0]
    t["days"] = sum(1 for r in rows if r["out"])
    t["per_day"] = round(t["out"] / t["days"]) if t["days"] else 0
    t["talk_pct"] = _pct(t["talk"], t["out"])
    t["next_pct"] = _pct(t["next"], t["rated"]); t["lost_pct"] = _pct(t["lost"], t["rated"])
    t["need_pct"] = _pct(t["need"], t["cards"]); t["objects_pct"] = _pct(t["objects"], t["cards"])
    t["done_pct"] = _pct(outcomes["договорились"], t["rated"])
    for r in rows:
        r["talk_pct"] = _pct(r["talk"], r["out"]); r["next_pct"] = _pct(r["next"], r["rated"])
    skills = [{"key": k, "name": n, "avg": round(skill_sum[k][0] / skill_sum[k][1], 2) if skill_sum[k][1] else None,
               "n": skill_sum[k][1]} for k, n in SKILLS]
    return {"total": t, "rows": rows, "outcomes": outcomes, "skills": skills}
