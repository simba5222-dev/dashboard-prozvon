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
        ("4. База исполнителей", [("saved_pct", "Названная техника уже в базе, %", "ratio:saved:checked", "%")]),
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


def bar_svg(vals: list[float | None], labels: list[str], unit: str) -> str:
    W, H, top, bot = 340, 120, 18, 20
    n = len(vals)
    mx = max([v for v in vals if v is not None] + [0.0001])
    bw = W / n
    parts = [f'<svg viewBox="0 0 {W} {H}" role="img" width="100%" preserveAspectRatio="xMidYMid meet">']
    parts.append(f'<line x1="0" x2="{W}" y1="{H-bot}" y2="{H-bot}" stroke="var(--line-2)"/>')
    for i, v in enumerate(vals):
        x = i * bw + bw * 0.18
        w = bw * 0.64
        last = i == n - 1
        if v is not None:
            h = (H - top - bot) * (v / mx) if mx else 0
            y = H - bot - h
            fill = "var(--accent)" if last else "var(--line-2)"
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{max(h,1):.1f}" rx="2" fill="{fill}"/>')
            parts.append(f'<text x="{x+w/2:.1f}" y="{y-4:.1f}" text-anchor="middle" font-size="10" fill="var(--ink-2)">{escape(_fmt(v, unit))}</text>')
        parts.append(f'<text x="{x+w/2:.1f}" y="{H-6}" text-anchor="middle" font-size="9" fill="var(--ink-3)">{escape(labels[i])}</text>')
    parts.append("</svg>")
    return "".join(parts)


def build(conn: sqlite3.Connection, login: str, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    kind = dict(MANAGERS)[login]
    cur_mon = monday(today)
    start = cur_mon - timedelta(weeks=WEEKS - 1)
    D = daily(conn, login, kind, start)
    mons = [start + timedelta(weeks=i) for i in range(WEEKS)]
    span = min((today - cur_mon).days, 4)           # сколько рабочих дней текущей недели прошло (0–4)
    labels = [f"{m:%d.%m}" for m in mons]
    weekly = []
    for i, m in enumerate(mons):
        last = i == WEEKS - 1
        weekly.append(_agg(D, m, m + timedelta(days=span if last else 4)))
    prev_same = _agg(D, mons[-2], mons[-2] + timedelta(days=span))
    groups = []
    for title, items in GROUPS[kind]:
        cards = []
        for key, label, spec, unit in items:
            vals = []
            for w in weekly:
                v = w.get(key, 0.0) if spec == "sum" else _value(spec, w)
                vals.append(v)
            cur = vals[-1]
            pv = prev_same.get(key, 0.0) if spec == "sum" else _value(spec, prev_same)
            badge, tone = "", ""
            if cur is not None and pv not in (None, 0):
                ch = (cur - pv) / abs(pv) * 100
                badge = f"{'+' if ch >= 0 else '−'}{abs(ch):.0f}% к прошлой неделе"
                tone = "up" if ch > 3 else "down" if ch < -3 else "flat"
            elif cur is not None and pv == 0 and cur:
                badge, tone = "в прошлую неделю было 0", "up"
            elif cur is None:
                badge = "нет данных"
            cards.append({"label": label, "now": _fmt(cur, unit), "badge": badge, "tone": tone, "svg": bar_svg(vals, labels, unit),
                          "prev": _fmt(pv, unit), "main": key == "revived_pct"})
        groups.append({"title": title, "cards": cards})
    cur_c, tot = weekly[-1], _agg(D, start, today)
    return {"login": login, "kind": kind, "groups": groups, "span": span + 1, "week_label": f"{cur_mon:%d.%m}",
            "no_sum_i": int(tot.get("no_sum_i", 0))}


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
    CACHE.parent.mkdir(exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CACHE)
    return len(out)
