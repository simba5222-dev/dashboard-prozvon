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
SCRIPT = [("past", "1. Назвал конкретное прошлое клиента"), ("object_month", "2. Узнал объект и месяц старта"),
          ("price", "3. Назвал технику и цену"), ("objection", "4. Отработал возражение"),
          ("next_day_time", "5. Назвал день и время следующего шага")]
OUTCOMES = ["договорились", "перезвон назначен", "не решено", "отказ", "не по делу"]


# Один звонок приходит дважды: из ВАТС (длинный uid) и из Synergy (короткий uid, время по Москве).
# У Ткачевина с 09.11 таких пар 298 из 2 345 — без этого условия все счётчики завышены на ~13%.
NOT_TWIN = ("not (length({a}.uid)<12 and exists (select 1 from calls b where b.vats_login={a}.vats_login "
            "and b.direction={a}.direction and b.local_date={a}.local_date and length(b.uid)>=12 "
            "and substr(replace(b.client_phone,'+',''),-10)=substr(replace({a}.client_phone,'+',''),-10) "
            "and b.duration_sec={a}.duration_sec))")


def _pct(a: int, b: int):
    return round(100 * a / b) if b else None


def build(conn: sqlite3.Connection, login: str, since: str, until: str, talk_sec: int = 20, coach_map: dict | None = None) -> dict:
    days: dict[str, dict] = {}

    def day(d):
        return days.setdefault(d, {"date": d, "out": 0, "talk": 0, "phones": set(), "minutes": 0.0, "rated": 0,
                                   "next": 0, "lost": 0, "need": 0, "objects": 0, "cards": 0})

    for r in conn.execute(
        "select local_date d, client_phone p, coalesce(duration_sec,0) s from calls "
        "where vats_login=? and direction='out' and is_demo=0 and local_date between ? and ? and " + NOT_TWIN.format(a="calls"),
            (login, since, until)):
        x = day(r["d"]); x["out"] += 1
        if r["s"] >= talk_sec:
            x["talk"] += 1; x["minutes"] += r["s"] / 60; x["phones"].add(r["p"])

    script_sum = {k: [0.0, 0] for k, _ in SCRIPT}
    outcomes = {k: 0 for k in OUTCOMES}
    skill_sum = {k: [0.0, 0] for k, _ in SKILLS}
    if coach_map is None:
        coach_map = coach_for_login(conn, login)
    # разбор берём по самому звонку или по его двойнику (ВАТС↔Synergy) — так же, как в списке звонков за цифрой
    for r in conn.execute(
        "select uid, local_date d from calls where vats_login=? and direction='out' and is_demo=0 and local_date between ? and ? and "
            + NOT_TWIN.format(a="calls"), (login, since, until)).fetchall():
        j = coach_map.get(r["uid"])
        if not j or not j.get("relevant"):
            continue
        x = day(r["d"]); x["rated"] += 1
        x["next"] += bool(j.get("next_date")); x["lost"] += bool(j.get("lost_chance"))
        if j.get("outcome") in outcomes:
            outcomes[j["outcome"]] += 1
        for k, v in (j.get("script") or {}).items():
            if k in script_sum and isinstance(v, (int, float)):
                script_sum[k][0] += v; script_sum[k][1] += 1
        for k, v in (j.get("skills") or {}).items():
            if k in skill_sum and isinstance(v, (int, float)):
                skill_sum[k][0] += v; skill_sum[k][1] += 1

    for r in conn.execute(
        "select k.local_date d, s.need_filled n, s.objects_filled o from card_checks s join calls k on k.uid=s.call_uid "
        "where k.vats_login=? and k.direction='out' and k.is_demo=0 and coalesce(k.duration_sec,0)>=? and k.local_date between ? and ? and " + NOT_TWIN.format(a="k"),
            (login, talk_sec, since, until)):
        x = day(r["d"]); x["cards"] += 1; x["need"] += bool(r["n"]); x["objects"] += bool(r["o"])

    rows = []
    for d in sorted(days, reverse=True):
        x = days[d]; x["clients"] = len(x.pop("phones")); x["minutes"] = round(x["minutes"])
        rows.append(x)
    t = {k: sum(r[k] for r in rows) for k in ("out", "talk", "minutes", "rated", "next", "lost", "need", "objects", "cards")}
    t["clients"] = conn.execute(
        "select count(distinct client_phone) from calls where vats_login=? and direction='out' and is_demo=0 "
        "and coalesce(duration_sec,0)>=? and local_date between ? and ? and " + NOT_TWIN.format(a="calls"), (login, talk_sec, since, until)).fetchone()[0]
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
    script = [{"key": k, "name": n, "pct": round(100 * script_sum[k][0] / (2 * script_sum[k][1])) if script_sum[k][1] else None,
               "n": script_sum[k][1]} for k, n in SCRIPT]
    script.append({"key": "card", "name": "Запись в карточке (потребность или объекты)", "n": t["cards"],
                   "pct": _pct(t["need"] + t["objects"], 2 * t["cards"])})
    return {"script_raw": script_sum, "script": script, "total": t, "rows": rows, "outcomes": outcomes, "skills": skills}


def _script_pct(b: dict):
    vals = [s["pct"] for s in b["script"] if s["key"] != "card" and s["pct"] is not None]
    return round(sum(vals) / len(vals)) if vals else None


def week_starts(today: str, n: int) -> list[str]:
    """Понедельники последних n недель, старые слева."""
    from datetime import date, timedelta
    d = date.fromisoformat(today)
    mon = d - timedelta(days=d.weekday())
    return [(mon - timedelta(weeks=i)).isoformat() for i in range(n - 1, -1, -1)]


def team(conn: sqlite3.Connection, logins: list[tuple[str, str]], since: str, until: str, today: str,
         talk_sec: int = 20, weeks: int = 8) -> dict:
    """Сводка по отделу: итоги за период и понедельный ряд по каждому менеджеру.

    Работает на любое число людей: каждый — свои запросы к одной базе, без списков в коде.
    Рост = последняя неделя против предыдущей (по разговорам и по доле «договорились о шаге»).
    """
    from datetime import date, timedelta
    ws = week_starts(today, weeks)
    people = []
    for login, name in logins:
        cached = load_daily(conn, login, min(since, ws[0]), max(until, today))
        if cached is not None and max(r["day"] for r in cached) >= (date.fromisoformat(today) - timedelta(days=2)).isoformat():
            by = {r["day"]: r for r in cached}

            def agg(a, b, by=by):
                return aggregate([r for d, r in by.items() if a <= d <= b])
            ta = agg(since, until)
            tot_t, tot_script = ta["t"], ta["script"]
            series = []
            for w in ws:
                e = min((date.fromisoformat(w) + timedelta(days=6)).isoformat(), today)
                x = agg(w, e)
                series.append({"week": w, "end": e, "talk": x["t"]["talk"], "out": x["t"]["out"], "next_pct": x["t"]["next_pct"],
                               "lost_pct": x["t"]["lost_pct"], "script_pct": x["script"], "rated": x["t"]["rated"]})
        else:
            cm = coach_for_login(conn, login)
            tb = build(conn, login, since, until, talk_sec, cm)
            tot_t, tot_script = tb["total"], _script_pct(tb)
            series = []
            for w in ws:
                e = min((date.fromisoformat(w) + timedelta(days=6)).isoformat(), today)
                b = build(conn, login, w, e, talk_sec, cm)
                series.append({"week": w, "end": e, "talk": b["total"]["talk"], "out": b["total"]["out"], "next_pct": b["total"]["next_pct"],
                               "lost_pct": b["total"]["lost_pct"], "script_pct": _script_pct(b), "rated": b["total"]["rated"]})
        last, prev = series[-1], series[-2] if len(series) > 1 else None
        people.append({"login": login, "name": name, "t": tot_t, "script": tot_script, "series": series,
                       "d_talk": (last["talk"] - prev["talk"]) if prev else None,
                       "d_next": (last["next_pct"] - prev["next_pct"]) if prev and None not in (last["next_pct"], prev["next_pct"]) else None})
    tt = {k: sum(p["t"][k] for p in people) for k in ("out", "talk", "rated", "next", "lost", "need", "objects", "cards")}
    tt["talk_pct"] = _pct(tt["talk"], tt["out"]); tt["next_pct"] = _pct(tt["next"], tt["rated"]); tt["lost_pct"] = _pct(tt["lost"], tt["rated"])
    return {"people": people, "total": tt, "weeks": ws}


def call_coach(conn: sqlite3.Connection, uid: str):
    """Разбор звонка тренером; если разобран двойник (ВАТС↔Synergy) — берём его."""
    ids = [uid]
    me = conn.execute("select vats_login, direction, local_date, duration_sec, client_phone from calls where uid=?", (uid,)).fetchone()
    if me:
        for r in conn.execute(
            "select uid from calls where vats_login=? and direction=? and local_date=? and duration_sec=? and uid<>? "
            "and substr(replace(client_phone,'+',''),-10)=substr(replace(?,'+',''),-10)",
                (me["vats_login"], me["direction"], me["local_date"], me["duration_sec"], uid, me["client_phone"])):
            ids.append(r["uid"])
    for i in ids:
        r = conn.execute("select result_json from coach_calls where call_uid=?", (i,)).fetchone()
        if r:
            try:
                return json.loads(r["result_json"])
            except (TypeError, ValueError):
                return None
    return None


METRICS = {
    "out": "Исходящие звонки", "talk": "Разговоры", "rated": "Разобранные разговоры по делу",
    "next": "Разговоры с датой следующего контакта", "nonext": "Разобранные разговоры без даты следующего контакта",
    "done": "Закончились «договорились»", "lost": "Упущенный шанс",
    "need": "Потребность записана в карточке", "no_need": "Потребность НЕ записана в карточке",
    "objects": "Объекты записаны в карточке", "no_objects": "Объекты НЕ записаны в карточке",
    "outcome": "Исход разговора",
}
for _k, _n in SCRIPT:
    METRICS["bad_" + _k] = "Не сделано: " + _n[3:]
    METRICS["ok_" + _k] = "Сделано: " + _n[3:]


SEARCH_SKILLS = [("intro", "Представился и объяснил, что ищет"), ("request", "Точно назвал технику, дату, место и объём"),
                 ("availability", "Выяснил, есть ли техника на дату"), ("price", "Узнал цену, единицу и НДС"),
                 ("busy_date", "Если занято — спросил, когда освободится"), ("more", "Спросил, что ещё есть в парке"),
                 ("next_step", "Закрепил договорённость: бронь, перезвон, время"), ("tone", "Тон")]
for _k, _n in SEARCH_SKILLS + SKILLS:
    METRICS.setdefault("sk0_" + _k, "Не сделано: " + _n)
    METRICS.setdefault("sk2_" + _k, "Сделано хорошо: " + _n)


def calls_list(conn: sqlite3.Connection, logins: list[str], since: str, until: str, metric: str,
               talk_sec: int = 20, outcome: str = "", limit: int = 3000) -> list[dict]:
    """Звонки, из которых сложена цифра на странице: тот же отбор, что в build(), но построчно."""
    if not logins:
        return []
    ph = ",".join("?" * len(logins))
    base_sql = ("select k.uid, k.vats_login, k.local_date, k.started_at, k.client_phone, coalesce(k.duration_sec,0) dur, "
                "m.display_name name from calls k left join managers m on m.vats_login=k.vats_login "
                f"where k.vats_login in ({ph}) and k.direction='out' and k.is_demo=0 and k.local_date between ? and ? and "
                + NOT_TWIN.format(a="k"))
    args = [*logins, since, until]
    rows = {}
    for r in conn.execute(base_sql + " order by k.started_at desc", args):
        rows[r["uid"]] = dict(r)
    if metric == "out":
        out = list(rows.values())
    elif metric == "talk":
        out = [r for r in rows.values() if r["dur"] >= talk_sec]
    else:
        talks = {u: r for u, r in rows.items() if r["dur"] >= talk_sec}
        # тренерские разбор: берём разбор самого звонка или его двойника
        coach = {}
        for u in rows:
            cj = call_coach(conn, u)
            if cj and cj.get("relevant"):
                coach[u] = cj
        card = {r["call_uid"]: r for r in conn.execute(
            f"select call_uid, need_filled, objects_filled from card_checks where call_uid in ({','.join('?' * len(talks))})",
            list(talks)) } if talks else {}
        out = []
        for u, r in rows.items():
            cj = coach.get(u)
            keep = False
            if metric == "rated":
                keep = cj is not None
            elif metric == "next":
                keep = bool(cj and cj.get("next_date"))
            elif metric == "nonext":
                keep = bool(cj and not cj.get("next_date"))
            elif metric == "done":
                keep = bool(cj and cj.get("outcome") == "договорились")
            elif metric == "lost":
                keep = bool(cj and cj.get("lost_chance"))
            elif metric == "outcome":
                keep = bool(cj and cj.get("outcome") == outcome)
            elif metric in ("need", "no_need", "objects", "no_objects"):
                c = card.get(u)
                if c is not None:
                    f = bool(c["need_filled"] if "need" in metric else c["objects_filled"])
                    keep = f if metric in ("need", "objects") else not f
            elif metric.startswith(("sk0_", "sk2_")) and cj:
                v = (cj.get("skills") or {}).get(metric.split("_", 1)[1])
                keep = (v == 0) if metric.startswith("sk0_") else (v == 2)
            elif metric.startswith(("bad_", "ok_")) and cj:
                v = (cj.get("script") or {}).get(metric.split("_", 1)[1])
                keep = (v == 0) if metric.startswith("bad_") else (v == 2)
            if keep:
                r["coach"] = cj
                out.append(r)
        return out[:limit]
    for r in out:
        r["coach"] = None
    return out[:limit]


def coach_for_login(conn: sqlite3.Connection, login: str) -> dict:
    """uid звонка → разбор тренера (с учётом двойников) одним проходом, без запроса на каждый звонок."""
    res = {}
    for r in conn.execute("select call_uid, result_json from coach_calls where vats_login=?", (login,)):
        try:
            res[r["call_uid"]] = json.loads(r["result_json"])
        except (TypeError, ValueError):
            pass
    # двойники: у короткого uid есть длинный с тем же клиентом, днём и длительностью
    for r in conn.execute(
        "select a.uid short, b.uid long from calls a join calls b on b.vats_login=a.vats_login and b.direction=a.direction "
        "and b.local_date=a.local_date and b.duration_sec=a.duration_sec and length(b.uid)>=12 "
        "and substr(replace(b.client_phone,'+',''),-10)=substr(replace(a.client_phone,'+',''),-10) "
        "where a.vats_login=? and length(a.uid)<12 and a.direction='out'", (login,)):
        if r["long"] not in res and r["short"] in res:
            res[r["long"]] = res[r["short"]]
    return res


# ───────────── ночной пересчёт: одна строка на менеджера и день ─────────────
DAILY_SCHEMA = """CREATE TABLE IF NOT EXISTS kpi_daily (
    vats_login TEXT NOT NULL, day TEXT NOT NULL, data_json TEXT NOT NULL, built_at TEXT NOT NULL,
    PRIMARY KEY (vats_login, day))"""
SUM_KEYS = ("out", "talk", "minutes", "rated", "next", "lost", "need", "objects", "cards")


def ensure_daily(conn: sqlite3.Connection) -> None:
    conn.execute(DAILY_SCHEMA)
    conn.commit()


def daily_data(conn: sqlite3.Connection, login: str, day: str, talk_sec: int, coach_map: dict) -> dict:
    b = build(conn, login, day, day, talk_sec, coach_map)
    d = {k: b["total"][k] for k in SUM_KEYS}
    d["outcomes"] = b["outcomes"]
    d["script_raw"] = b["script_raw"]
    return d


def rebuild(conn: sqlite3.Connection, logins: list[str], since: str, until: str, talk_sec: int = 20) -> int:
    """Пересчитать строки kpi_daily за период (включительно). Возвращает число записанных дней."""
    from datetime import date, datetime, timedelta, timezone
    ensure_daily(conn)
    n = 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for login in logins:
        cm = coach_for_login(conn, login)
        d = date.fromisoformat(since)
        end = date.fromisoformat(until)
        while d <= end:
            day = d.isoformat()
            data = daily_data(conn, login, day, talk_sec, cm)
            conn.execute("INSERT OR REPLACE INTO kpi_daily VALUES (?,?,?,?)", (login, day, json.dumps(data, ensure_ascii=False), now))
            n += 1
            d += timedelta(days=1)
        conn.commit()
    return n


def load_daily(conn: sqlite3.Connection, login: str, since: str, until: str) -> list[dict] | None:
    """Строки кэша за период; None — кэша нет (таблицы нет или она пуста для этого человека)."""
    try:
        rows = conn.execute("select day, data_json from kpi_daily where vats_login=? and day between ? and ?", (login, since, until)).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    return [{"day": r["day"], **json.loads(r["data_json"])} for r in rows]


def aggregate(rows: list[dict]) -> dict:
    """Сложить дни: те же показатели, что build()['total'] (кроме разных клиентов — их нельзя сложить по дням)."""
    t = {k: sum(r[k] for r in rows) for k in SUM_KEYS}
    t["days"] = sum(1 for r in rows if r["out"])
    outcomes = {k: sum(r["outcomes"].get(k, 0) for r in rows) for k in OUTCOMES}
    raw = {k: [sum(r["script_raw"].get(k, [0, 0])[0] for r in rows), sum(r["script_raw"].get(k, [0, 0])[1] for r in rows)] for k, _ in SCRIPT}
    t["talk_pct"] = _pct(t["talk"], t["out"]); t["next_pct"] = _pct(t["next"], t["rated"]); t["lost_pct"] = _pct(t["lost"], t["rated"])
    t["done_pct"] = _pct(outcomes["договорились"], t["rated"])
    vals = [round(100 * v[0] / (2 * v[1])) for v in raw.values() if v[1]]
    return {"t": t, "script": round(sum(vals) / len(vals)) if vals else None}
