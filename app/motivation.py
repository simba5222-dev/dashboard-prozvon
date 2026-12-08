"""Страница «Мотивация» (04.12.2026): недельные показатели менеджеров в графиках, сравнение с прошлыми неделями.

Три менеджера: Ткачевин и Кудрин (тёплый прозвон), Никитин (поиск техники). Всё считается из нашей базы (звонки, заявки, задачи,
проверки карточек, разбор разговоров) и из кэша сделок CRM `data/motivation/deals_new.json` (его обновляет `scripts/motivation_refresh.py`).
Главный показатель прозвона — «оживление»: клиент из пула «не работали 3+ мес», с которым был разговор от 20 с, и у компании за 60 дней
после этого появилась сделка. Дельта сделки = Сумма З − Сумма И, бонус — 3 % от дельты совершённых сделок.
Сравнение «к прошлой неделе» честное: текущая неделя неполная, её сравнивают с тем же числом рабочих дней прошлой.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "motivation" / "deals_new.json"
CO_CACHE = ROOT / "data" / "motivation" / "co_deals.json"   # сделки, где менеджер — соисполнитель
WEEKS = 8
WINDOW = 60
BONUS_RATE = 0.03
DONE_NAMES = {"Работа завершена", "Период закрыт", "Выполнена"}
MANAGERS = [("ткачевин", "прозвон"), ("никитин", "поиск"), ("кудрин", "прозвон")]

# (ключ, подпись, вид, числитель/знаменатель или ключ, формат)  вид: sum | ratio | avg
GROUPS = {
    "прозвон": [
        ("ГЛАВНОЕ: оживление клиентов", [("reached", "Дозвонился до клиентов пула", "sum", ""), ("revived", "У них появилась сделка", "sum", ""),
                                         ("revived_pct", "% оживления", "ratio:revived:reached", "%")]),
        ("1. Звонки", [("out", "Исходящих", "sum", ""), ("talk", "Разговоров от 20 с", "sum", "")]),
        ("2. Заявки", [("orders", "Заявок создано", "sum", ""), ("orders_won", "Из них дошло до сделки", "sum", "")]),
        ("3. Задачи", [("tasks", "Задач поставлено", "sum", ""), ("tasks_done", "Задач выполнено", "sum", "")]),
        ("4. Наполнение карточки", [("need_pct", "Потребность заполнена, %", "ratio:need:cards", "%"), ("obj_pct", "Объекты заполнены, %", "ratio:obj:cards", "%"),
                                    ("inn_pct", "ИНН заполнен, %", "ratio:inn:cards", "%")]),
        ("5. Дельта и бонус 3 %", [("delta", "Дельта совершённых сделок, ₽", "sum", "₽"), ("bonus", "Бонус 3 %, ₽", "sum", "₽")]),
    ],
    "поиск": [
        ("1. Звонки", [("out", "Исходящих", "sum", ""), ("talk", "Разговоров от 20 с", "sum", "")]),
        ("2. Заявки", [("orders", "Заявок создано", "sum", ""), ("orders_won", "Из них дошло до сделки", "sum", "")]),
        ("3. Задачи", [("tasks", "Задач поставлено", "sum", ""), ("tasks_done", "Задач выполнено", "sum", "")]),
        ("4. База исполнителей", [("added", "Добавил транспорта (новых карточек)", "sum", ""),
                                  ("saved_pct", "Названная техника уже в базе, %", "ratio:saved:checked", "%")]),
        ("6. Сделки, где он соисполнитель", [("co_deals", "Сделок с его участием", "sum", ""), ("co_done", "Из них завершено", "sum", ""),
                                             ("co_sum", "Сумма таких сделок, ₽", "sum", "₽")]),
        ("5. Качество разговора (0–2)", [("sk_price", "Узнал цену", "avg:sk_price", ""), ("sk_availability", "Спросил, есть ли свободная", "avg:sk_availability", ""),
                                         ("sk_next_step", "Договорился о следующем шаге", "avg:sk_next_step", "")]),
    ],
}


def d10(p: Any) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _load_maps() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    ph2co: dict[str, str] = {}
    ct2co: dict[str, str] = {}
    names: dict[str, str] = {}
    files = [ROOT / "data/call_plan/pool.json"]
    try:
        pool = json.loads(files[0].read_text(encoding="utf-8"))["pool"]
    except (OSError, ValueError, KeyError):
        pool = []
    rows = list(pool)
    for f in list((ROOT / "data/call_plan").rglob("day_plan_*.json")) + list((ROOT / "data/call_plan").rglob("top*.json")):
        try:
            x = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows += x if isinstance(x, list) else []
    for r in rows:
        co = str(r.get("company_id") or "")
        if not co:
            continue
        if r.get("phone"):
            ph2co.setdefault(d10(r["phone"]), co)
        if r.get("contact_id"):
            ct2co.setdefault(str(r["contact_id"]), co)
        names.setdefault(co, r.get("company") or co)
    return ph2co, ct2co, names


def _deals() -> list[dict]:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _co_deals(login: str) -> list[dict]:
    try:
        return json.loads(CO_CACHE.read_text(encoding="utf-8")).get(login, [])
    except (OSError, ValueError):
        return []


def _is_done(x: dict) -> bool:
    return x.get("kind") == "won" or x.get("stage") in DONE_NAMES


def cache_time() -> str:
    try:
        return datetime.fromtimestamp(CACHE.stat().st_mtime).strftime("%d.%m %H:%M")
    except OSError:
        return "не загружен"


def daily(conn: sqlite3.Connection, login: str, kind: str, since: date) -> dict[date, dict[str, float]]:
    """Счётчики по дням: всё, из чего потом складываются недели."""
    D: dict[date, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    s = since.isoformat()
    m = conn.execute("SELECT display_name FROM managers WHERE vats_login=?", (login,)).fetchone()
    fio = (m[0] if m else login).split()[0]
    ph2co, ct2co, names = _load_maps()
    first_talk: dict[str, date] = {}
    for r in conn.execute("SELECT local_date d, client_phone p, duration_sec sec FROM calls WHERE vats_login=? AND local_date>=? AND direction='out' AND is_demo=0 ORDER BY started_at", (login, s)):
        d = date.fromisoformat(r["d"])
        D[d]["out"] += 1
        if (r["sec"] or 0) >= 20:
            D[d]["talk"] += 1
            c = ph2co.get(d10(r["p"]))
            if c:
                first_talk.setdefault(c, d)
    for r in conn.execute("SELECT created_at, stage_kind FROM call_orders WHERE responsible LIKE ? AND substr(created_at,1,10)>=? AND is_demo=0", (fio + "%", s)):
        d = date.fromisoformat(r["created_at"][:10])
        D[d]["orders"] += 1
        D[d]["orders_won"] += r["stage_kind"] == "won"
    for r in conn.execute("SELECT created_at, completed_at FROM call_tasks WHERE responsible LIKE ? AND is_demo=0", (fio + "%",)):
        if (r["created_at"] or "")[:10] >= s:
            D[date.fromisoformat(r["created_at"][:10])]["tasks"] += 1
        if (r["completed_at"] or "")[:10] >= s:
            D[date.fromisoformat(r["completed_at"][:10])]["tasks_done"] += 1
    if kind == "прозвон":
        for r in conn.execute("""SELECT c.local_date d, k.need_filled nf, k.objects_filled ob, k.inn_filled inn FROM card_checks k JOIN calls c ON c.uid=k.call_uid
                                  WHERE c.vats_login=? AND c.local_date>=? AND k.is_demo=0""", (login, s)):
            d = date.fromisoformat(r["d"])
            D[d]["cards"] += 1
            D[d]["need"] += bool(r["nf"]); D[d]["obj"] += bool(r["ob"]); D[d]["inn"] += bool(r["inn"])
        by_co: dict[str, list[dict]] = defaultdict(list)
        for x in _deals():
            by_co[x.get("company_id") or ct2co.get(x.get("contact_id") or "", "")].append(x)
        for c, t0 in first_talk.items():
            ds = [x for x in by_co.get(c, []) if t0 <= date.fromisoformat(x["created"]) <= t0 + timedelta(days=WINDOW)]
            D[t0]["reached"] += 1
            D[t0]["revived"] += bool(ds)
            for x in ds:
                if x.get("kind") == "won" or x.get("stage") in DONE_NAMES:
                    if x.get("sum_z") and x.get("sum_i") is not None:
                        D[t0]["delta"] += x["sum_z"] - x["sum_i"]
                    else:
                        D[t0]["no_sum_i"] += 1
        for d in D:
            D[d]["bonus"] = D[d].get("delta", 0) * BONUS_RATE
    else:
        for r in conn.execute("""SELECT local_date d, COUNT(DISTINCT entity_id) n FROM activities
                                  WHERE vats_login=? AND local_date>=? AND entity_type='Transport'
                                    AND action='create' AND scenario='' GROUP BY local_date""", (login, s)):
            D[date.fromisoformat(r["d"])]["added"] += r["n"]
        for x in _co_deals(login):        # сделки, где он соисполнитель, — по дате создания сделки
            if x.get("created", "") >= s:
                d = date.fromisoformat(x["created"])
                D[d]["co_deals"] += 1
                D[d]["co_done"] += _is_done(x)
                D[d]["co_sum"] += x.get("sum_z") or 0
        for r in conn.execute("SELECT local_date d, verdict v FROM search_checks WHERE vats_login=? AND local_date>=? AND is_demo=0 AND verdict IN ('all_saved','missing','no_cards')", (login, s)):
            d = date.fromisoformat(r["d"])
            D[d]["checked"] += 1
            D[d]["saved"] += r["v"] == "all_saved"
        try:
            coach = conn.execute("SELECT local_date d, result_json FROM coach_calls WHERE vats_login=? AND local_date>=?", (login, s)).fetchall()
        except sqlite3.OperationalError:      # таблица разбора создаётся скриптом разбора, в пустой базе её нет
            coach = []
        for r in coach:
            try:
                a = json.loads(r["result_json"])
            except ValueError:
                continue
            if not a.get("relevant"):
                continue
            d = date.fromisoformat(r["d"])
            for k in ("price", "availability", "next_step"):
                v = (a.get("skills") or {}).get(k)
                if v is not None:
                    D[d][f"sk_{k}_sum"] += v
                    D[d][f"sk_{k}_n"] += 1
    return D


def _agg(D: dict, a: date, b: date) -> dict[str, float]:
    out: dict[str, float] = defaultdict(float)
    d = a
    while d <= b:
        for k, v in D.get(d, {}).items():
            out[k] += v
        d += timedelta(days=1)
    return out


def _value(spec: str, c: dict[str, float]) -> float | None:
    if spec == "sum":
        return None
    kind, *p = spec.split(":")
    if kind == "ratio":
        return (c.get(p[0], 0) / c[p[1]]) if c.get(p[1]) else None
    if kind == "avg":
        n = c.get(p[0] + "_n", 0)
        return (c.get(p[0] + "_sum", 0) / n) if n else None
    return None


def _fmt(v: float | None, unit: str) -> str:
    if v is None:
        return "—"
    if unit == "%":
        return f"{v * 100:.0f}%"
    if unit == "₽":
        return f"{v:,.0f}".replace(",", " ")
    return f"{v:.2f}" if v != int(v) and abs(v) < 10 else f"{v:,.0f}".replace(",", " ")


def line_svg(vals: list[float | None], labels: list[str], unit: str, partial_last: bool = True) -> str:
    """Кривая с точками: видно динамику, а не только последний столбец.

    Последняя точка — идущий период, он неполный: рисуем её пустым кружком, а
    отрезок к ней пунктиром, чтобы незавершённый период не читался как провал.
    """
    W, H, top, bot, pad = 340, 130, 22, 22, 16
    n = len(vals)
    pts = [v for v in vals if v is not None]
    mx = max(pts + [0.0001])
    mn = min(pts + [0])
    span = (mx - mn) or 1.0
    step = (W - 2 * pad) / max(n - 1, 1)

    def xy(i: int, v: float) -> tuple[float, float]:
        return pad + i * step, top + (H - top - bot) * (1 - (v - mn) / span)

    parts = [f'<svg viewBox="0 0 {W} {H}" role="img" width="100%" preserveAspectRatio="xMidYMid meet">']
    parts.append(f'<line x1="{pad}" x2="{W - pad}" y1="{H - bot}" y2="{H - bot}" stroke="var(--line-2)"/>')
    known = [(i, v) for i, v in enumerate(vals) if v is not None]
    if len(known) >= 2:
        solid = known[:-1] if partial_last and known[-1][0] == n - 1 else known
        if len(solid) >= 2:
            line = " ".join(f"{xy(i, v)[0]:.1f},{xy(i, v)[1]:.1f}" for i, v in solid)
            area = f"{xy(solid[0][0], 0)[0]:.1f},{H - bot} {line} {xy(solid[-1][0], 0)[0]:.1f},{H - bot}"
            parts.append(f'<polygon points="{area}" fill="var(--accent-soft)" opacity=".7"/>')
            parts.append(f'<polyline points="{line}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round"/>')
        if partial_last and known[-1][0] == n - 1 and len(known) >= 2:
            (i0, v0), (i1, v1) = known[-2], known[-1]
            parts.append(f'<line x1="{xy(i0, v0)[0]:.1f}" y1="{xy(i0, v0)[1]:.1f}" x2="{xy(i1, v1)[0]:.1f}" y2="{xy(i1, v1)[1]:.1f}" '
                         'stroke="var(--accent)" stroke-width="2" stroke-dasharray="4 3"/>')
    peak = max(known, key=lambda a: a[1])[0] if known else -1
    for i, v in known:
        x, y = xy(i, v)
        last = i == n - 1
        if last and partial_last:
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="var(--surface)" stroke="var(--accent)" stroke-width="2"/>')
        else:
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="var(--accent)"/>')
        if last or i == peak:
            parts.append(f'<text x="{x:.1f}" y="{y - 8:.1f}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--ink)">{escape(_fmt(v, unit))}</text>')
    step_lbl = 1 if n <= 8 else 2
    for i, lab in enumerate(labels):
        if i % step_lbl == 0 or i == n - 1:
            parts.append(f'<text x="{pad + i * step:.1f}" y="{H - 7}" text-anchor="middle" font-size="9" fill="var(--ink-3)">{escape(lab)}</text>')
    parts.append("</svg>")
    return "".join(parts)


MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
PERIODS = {"day": "День", "week": "Неделя", "month": "Месяц"}
VS = {"day": "ко вчера", "week": "к прошлой неделе", "month": "к прошлому месяцу"}


def _month_start(d: date, back: int = 0) -> date:
    m = d.month - 1 - back
    return date(d.year + m // 12, m % 12 + 1, 1)


def _periods(today: date, period: str):
    """(ряд для кривой, текущий период, период сравнения, подписи) — всё с границами по датам."""
    if period == "day":
        days = [today - timedelta(days=13 - k) for k in range(14)]
        series = [(d, d) for d in days]
        labels = [f"{d:%d.%m}" for d in days]
        cur, prev = (today, today), (today - timedelta(days=1), today - timedelta(days=1))
        title = f"Сегодня, {today.day} {MONTHS[today.month - 1]} ({WEEKDAYS[today.weekday()]}) — день ещё идёт"
        vs = f"сравнение со вчера, {prev[0]:%d.%m}"
    elif period == "week":
        cm = monday(today)
        mons = [cm - timedelta(weeks=7 - k) for k in range(8)]
        series = [(m, m + timedelta(days=6)) for m in mons[:-1]] + [(cm, today)]
        labels = [f"{m:%d.%m}" for m in mons]
        n = (today - cm).days
        cur = (cm, today)
        prev = (cm - timedelta(weeks=1), cm - timedelta(weeks=1) + timedelta(days=n))
        title = f"Неделя с {cm:%d.%m} по {today:%d.%m} — {n + 1} {'день' if n == 0 else 'дня' if n < 4 else 'дней'} из 7"
        vs = f"сравнение с {prev[0]:%d.%m}–{prev[1]:%d.%m}"
    else:
        starts = [_month_start(today, 5 - k) for k in range(6)]
        series = []
        for k, s in enumerate(starts):
            e = today if k == 5 else _month_start(today, 4 - k) - timedelta(days=1)
            series.append((s, e))
        labels = [f"{MONTHS[s.month - 1][:3]}" for s in starts]
        cs = starts[-1]
        ps = starts[-2]
        pe_full = cs - timedelta(days=1)
        pe = min(pe_full, ps + timedelta(days=(today - cs).days))
        cur, prev = (cs, today), (ps, pe)
        title = f"{MONTHS[cs.month - 1].capitalize()} {cs.year}: с {cs.day} по {today.day} — {(today - cs).days + 1} дн. из {(_month_start(today, -1) - cs).days}"
        vs = f"сравнение с {ps.day}–{pe.day} {MONTHS[ps.month - 1]}"
    return series, cur, prev, labels, title, vs


def build(conn: sqlite3.Connection, login: str, today: date | None = None, period: str = "week") -> dict[str, Any]:
    today = today or date.today()
    period = period if period in PERIODS else "week"
    kind = dict(MANAGERS)[login]
    series, cur, prev, labels, title, vs_text = _periods(today, period)
    D = daily(conn, login, kind, series[0][0])
    buckets = [_agg(D, a, b) for a, b in series]
    cur_c = _agg(D, *cur)
    prev_c = _agg(D, *prev)
    groups = []
    for gtitle, items in GROUPS[kind]:
        cards = []
        for key, label, spec, unit in items:
            vals = [(w.get(key, 0.0) if spec == "sum" else _value(spec, w)) for w in buckets]
            now = cur_c.get(key, 0.0) if spec == "sum" else _value(spec, cur_c)
            pv = prev_c.get(key, 0.0) if spec == "sum" else _value(spec, prev_c)
            vals[-1] = now
            badge, tone = "", ""
            if now is not None and pv not in (None, 0):
                ch = (now - pv) / abs(pv) * 100
                badge = f"{'+' if ch >= 0 else '−'}{abs(ch):.0f}% {VS[period]}"
                tone = "up" if ch > 3 else "down" if ch < -3 else "flat"
            elif now is not None and pv == 0 and now:
                badge, tone = {"day": "вчера было 0", "week": "на прошлой неделе было 0", "month": "в прошлом месяце было 0"}[period], "up"
            elif now is None:
                badge = "нет данных"
            cards.append({"label": label, "now": _fmt(now, unit), "badge": badge, "tone": tone,
                          "svg": line_svg(vals, labels, unit), "prev": _fmt(pv, unit), "main": key == "revived_pct"})
        groups.append({"title": gtitle, "cards": cards})
    tot = _agg(D, series[0][0], today)
    co_list = []
    if kind == "поиск":
        mine = sorted(_co_deals(login), key=lambda x: x.get("created", ""), reverse=True)
        a, b = cur[0].isoformat(), cur[1].isoformat()
        co_list = [x for x in mine if a <= x.get("created", "") <= b] or mine[:10]
        co_in_period = any(a <= x.get("created", "") <= b for x in mine)
    else:
        co_in_period = True
    return {"co_list": co_list, "co_in_period": co_in_period, "co_total": len(_co_deals(login)), "login": login, "kind": kind, "groups": groups, "period": period, "title": title, "vs": vs_text,
            "span": (cur[1] - cur[0]).days + 1, "no_sum_i": int(tot.get("no_sum_i", 0))}


def _refresh_co_deals(cl: Any, settings: Any, num: Any) -> None:
    """Сделки, где менеджер поиска записан соисполнителем (решение владельца 09.12.2026): только чтение."""
    import sqlite3 as sq
    db = sq.connect(f"file:{settings.db_path}?mode=ro", uri=True)
    users = {r[0]: str(r[1]) for r in db.execute(
        "SELECT vats_login, synergy_user FROM managers WHERE dept='поиск' AND active=1 AND synergy_user IS NOT NULL")}
    db.close()
    since = (date.today() - timedelta(days=200)).isoformat()
    out: dict[str, list[dict]] = {}
    for login, uid in users.items():
        rows_out: list[dict] = []
        for page in range(1, 40):
            q = cl.get("deals", per_page=50, page=page, sort="-created-at", include="stage,company",
                       **{"filter[performers]": uid})
            inc = {(i["type"], str(i["id"])): i.get("attributes") or {} for i in q.get("included") or []}
            rows = q.get("data") or []
            stop = False
            for d in rows:
                a = d.get("attributes") or {}
                if str(a.get("created-at") or "")[:10] < since:
                    stop = True
                    continue
                rel = d.get("relationships") or {}
                st, co = ((rel.get(k) or {}).get("data") for k in ("stage", "company"))
                stg = inc.get(("deal-stages", str(st["id"])), {}) if st else {}
                cu = a.get("customs") or {}
                rows_out.append({"id": str(d["id"]), "number": a.get("number"), "created": str(a.get("created-at") or "")[:10],
                                 "company": str(inc.get(("companies", str(co["id"])), {}).get("name") or "") if co else "",
                                 "stage": str(stg.get("name") or ""), "kind": str(stg.get("kind") or ""),
                                 "sum_z": num(cu.get("custom-11983")) or num(a.get("amount"))})
            if stop or len(rows) < 50:
                break
        out[login] = rows_out
    CO_CACHE.parent.mkdir(exist_ok=True)
    tmp = CO_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CO_CACHE)


def refresh_deals(settings: Any, since: str) -> int:
    """Читает сделки CRM (только чтение) и кладёт в кэш: компания, контакт, этап, Сумма З и Сумма И."""
    from app import collector as co
    cl = co.SynergyClient(base_url=settings.synergy_url, token=settings.synergy_api_token, timeout_sec=60.0)

    def num(v: Any) -> float | None:
        try:
            return float(str(v).replace(" ", "").replace(",", ".")) if v not in (None, "") else None
        except ValueError:
            return None

    out: list[dict] = []
    for page in range(1, 120):
        q = cl.get("deals", per_page=50, page=page, sort="-created-at", include="stage,company,contact")
        inc = {(i["type"], str(i["id"])): i.get("attributes") or {} for i in q.get("included") or []}
        rows = q.get("data") or []
        stop = False
        for d in rows:
            a = d.get("attributes") or {}
            if str(a.get("created-at") or "")[:10] < since:
                stop = True
                continue
            rel = d.get("relationships") or {}
            st, c_, ct = ((rel.get(k) or {}).get("data") for k in ("stage", "company", "contact"))
            stg = inc.get(("deal-stages", str(st["id"])), {}) if st else {}
            cu = a.get("customs") or {}
            hi, ri = num(cu.get("custom-11384")), num(cu.get("custom-99"))
            out.append({"id": str(d["id"]), "number": a.get("number"), "created": str(a.get("created-at") or "")[:10],
                        "company_id": str(c_["id"]) if c_ else "", "contact_id": str(ct["id"]) if ct else "",
                        "stage": str(stg.get("name") or ""), "kind": str(stg.get("kind") or ""),
                        "sum_z": num(cu.get("custom-11983")) or num(a.get("amount")),
                        "sum_i": num(cu.get("custom-11911")) or ((hi * ri) if hi and ri else None)})
        if stop or len(rows) < 50:
            break
    _refresh_co_deals(cl, settings, num)
    CACHE.parent.mkdir(exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CACHE)
    return len(out)
