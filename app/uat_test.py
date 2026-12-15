"""«УАТ-Тест»: пробный расчёт сдельной оплаты менеджеров по ТЗ от 20.11.2026 (редакция 4).

Работает ТОЛЬКО на чтение: сделки читаем из Synergy, ставки, доли и журнал храним в своей базе (таблицы uat_*).
В Synergy и в 1С ничего не пишем. Цель — отработать правила до того, как расчёт появится в УАТ, и затем сверить цифры.

Правила (ТЗ):
  * НДС выделяется из суммы строки по форме оплаты; налог на прибыль = (Всего − НДС) × ставка организации на дату услуги;
  * Дельта без налогов = (Σдох − НДС − НП) − (Σрасх − НДС − НП);
  * дельта участника = Дельта × Доля, ЗП = дельта участника × Ставка %, округление до копеек;
  * ставка: обычный заказчик — индивидуальная ставка менеджера; централизованный (ЦЗ) — персональная запись менеджера,
    иначе запись его группы; не нашли — расчёт блокируется, произвольная ставка не подставляется;
  * изменения ставок и групп действуют только с 1-го числа месяца, прежние значения хранятся;
  * сумма долей всех участников строго 1,00 (доли могут быть отрицательными и больше 1).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app.collector import SynergyClient
from app.config import Settings
from app.db import connect

logger = logging.getLogger("uat_test")
router = APIRouter()
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
from app import shadow as _shadow   # noqa: E402
_shadow.register(TEMPLATES)

VAT_PCT = 22.0
GROUPS = ("РОП-СПБ", "РОП-МСК", "М-СПБ", "М-МСК")
VAT_FORMS = {"БН", "БН с НДС"}        # форма оплаты, при которой НДС выделяется из суммы (как в вашем Excel: «БН» → 22%)
NO_TAX_FORMS = {"Нал"}
NO_TAX_ORGS = {"ИП"}                  # решение владельца 29.11.2026: «ИП» — это наличка, налоги здесь не учитываются (ни НДС, ни налог на прибыль)
KNOWN_FORMS = VAT_FORMS | NO_TAX_FORMS | {"БН без НДС"}   # все значения поля «Форма оплаты» в CRM; другое значение — ошибка данных                # допущение из Excel: с наличных налоги не считаются (в ТЗ не оговорено — уточнить)
GROUP_NAMES = {"Техноресурс", "СК Техноресурс", "Автолайн", "ИП", "Бастион"}

F = dict(hours_z="custom-11379", rate_z="custom-83", sum_z="custom-11983", org_z="custom-84", form_z="custom-11914",
         hours_i="custom-11384", rate_i="custom-99", sum_i="custom-11911", org_i="custom-102", form_i="custom-103",
         inn_z="custom-16356", start="custom-11912", end="custom-11913")

SCHEMA = """
CREATE TABLE IF NOT EXISTS uat_deals (deal_id TEXT PRIMARY KEY, number TEXT, data TEXT, loaded_at TEXT);
CREATE TABLE IF NOT EXISTS uat_people (id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS uat_shares (deal_id TEXT, manager_id TEXT, share REAL, PRIMARY KEY (deal_id, manager_id));
CREATE TABLE IF NOT EXISTS uat_tax (id INTEGER PRIMARY KEY AUTOINCREMENT, org TEXT, rate REAL, start TEXT, note TEXT, deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS uat_mgr (id INTEGER PRIMARY KEY AUTOINCREMENT, manager_id TEXT, grp TEXT, rate REAL, start TEXT, note TEXT, deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS uat_cz (id INTEGER PRIMARY KEY AUTOINCREMENT, inn TEXT, name TEXT, subj_type TEXT, subject TEXT, rate REAL, start TEXT, note TEXT, deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS uat_meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS uat_review (deal_id TEXT PRIMARY KEY, status TEXT, who TEXT, ts TEXT, comment TEXT, fp TEXT);
CREATE TABLE IF NOT EXISTS uat_checks (deal_id TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, who TEXT, ts TEXT, comment TEXT, auto TEXT, PRIMARY KEY (deal_id, kind));
CREATE TABLE IF NOT EXISTS uat_signoff (month TEXT, manager_id TEXT, who TEXT, ts TEXT, comment TEXT, PRIMARY KEY (month, manager_id));
CREATE TABLE IF NOT EXISTS uat_1c (kind TEXT, key TEXT, data TEXT, PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS uat_users (login TEXT PRIMARY KEY, name TEXT, role TEXT);
CREATE TABLE IF NOT EXISTS uat_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, who TEXT, what TEXT, old TEXT, new TEXT, why TEXT);
"""


# Роли (ТЗ п. 3.4: профиль «Расчёт ЗП менеджеров» — только уполномоченный финансовый менеджер):
#   owner   — всё, включая список пользователей;
#   finance — финансовый менеджер: ставки, группы ЦЗ, доли, загрузка сделок, проверка и подтверждение ведомости;
#   rop, viewer — только просмотр.
ROLES = {"owner": "владелец", "finance": "финансовый менеджер", "rop": "РОП (просмотр)", "viewer": "просмотр"}
WRITERS = {"owner", "finance"}


def _db(settings: Settings) -> sqlite3.Connection:
    conn = connect(settings.db_path)
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE uat_review ADD COLUMN fp TEXT")   # «отпечаток» сделки в момент проверки
    except sqlite3.OperationalError:
        pass
    for col in ("accrued REAL", "payable REAL"):          # цифры на момент подтверждения — чтобы заметить, что они потом изменились
        try:
            conn.execute(f"ALTER TABLE uat_signoff ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.row_factory = sqlite3.Row
    if not conn.execute("SELECT 1 FROM uat_users LIMIT 1").fetchone():
        conn.execute("INSERT INTO uat_users (login, name, role) VALUES ('owner', 'Владелец', 'owner')")
        conn.commit()
    if not conn.execute("SELECT 1 FROM uat_tax LIMIT 1").fetchone():
        # Стартовые ставки налога на прибыль — из вашего Excel (20%). ИП намеренно НЕ заполнен: ставка неизвестна, расчёт заблокируется.
        for org in ("Техноресурс", "СК Техноресурс", "Автолайн", "Бастион"):
            conn.execute("INSERT INTO uat_tax (org, rate, start, note) VALUES (?,?,?,?)", (org, 20.0, "2020-01-01", "по Excel, проверить"))
        conn.commit()
    return conn


def _log(conn, who: str, what: str, old: Any, new: Any, why: str = "") -> None:
    conn.execute("INSERT INTO uat_log (ts, who, what, old, new, why) VALUES (?,?,?,?,?,?)",
                 (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), who or "?", what,
                  json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False), why))


def r2(x: float) -> float:
    return round(x + (1e-9 if x >= 0 else -1e-9), 2)


# ───────────────────────── расчёт (чистые функции) ─────────────────────────

class Blocked(Exception):
    """Расчёт заблокирован: не хватает настройки. Текст показываем пользователю."""


def vat_part(total: float, form: str) -> float:
    return r2(total * VAT_PCT / (100 + VAT_PCT)) if form in VAT_FORMS else 0.0


def profit_tax(total: float, vat: float, rate_pct: float, form: str) -> float:
    return 0.0 if form in NO_TAX_FORMS else r2((total - vat) * rate_pct / 100)


def _active(rows: list[sqlite3.Row], on: str):
    ok = [r for r in rows if r["start"] <= on]
    return max(ok, key=lambda r: (r["start"], r["id"])) if ok else None


def tax_rate(conn, org: str, on: str) -> float:
    org = (org or "").strip()
    rows = conn.execute("SELECT * FROM uat_tax WHERE deleted=0 AND org=?", (org,)).fetchall()
    rec = _active(rows, on)
    if not rec:
        raise Blocked(f"нет ставки налога на прибыль для организации «{org or 'не указана'}» на {on} — заполните регистр «Ставки налога на прибыль»")
    return float(rec["rate"])


def mgr_group(conn, manager_id: str, on: str):
    return _active(conn.execute("SELECT * FROM uat_mgr WHERE deleted=0 AND manager_id=?", (manager_id,)).fetchall(), on)


def pick_rate(conn, manager_id: str, name: str, inn: str, on: str) -> tuple[float, str]:
    """Ставка вознаграждения менеджера (ТЗ п. 2.2.1). Возвращает (процент, источник)."""
    m = mgr_group(conn, manager_id, on)
    cz_rows = conn.execute("SELECT * FROM uat_cz WHERE deleted=0 AND inn=?", (inn or "",)).fetchall() if inn else []
    if cz_rows:
        pers = _active([r for r in cz_rows if r["subj_type"] == "user" and r["subject"] == manager_id], on)
        if pers:
            return float(pers["rate"]), "ЦЗ: персональная"
        if not m:
            raise Blocked(f"менеджер «{name}» не найден в регистре «Ставки менеджеров» — не определить группу ЦЗ")
        grp = _active([r for r in cz_rows if r["subj_type"] == "group" and r["subject"] == m["grp"]], on)
        if grp:
            return float(grp["rate"]), f"ЦЗ: группа {m['grp']}"
        raise Blocked(f"у централизованного заказчика (ИНН {inn}) нет ставки для менеджера «{name}» и для группы {m['grp']} — заполните регистр «Централизованные заказчики»")
    if not m:
        raise Blocked(f"нет индивидуальной ставки менеджера «{name}» на {on} — заполните регистр «Ставки менеджеров»")
    return float(m["rate"]), "индивидуальная"


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _first(v: Any) -> str:
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip()


def _d(v: Any) -> str:
    return str(v or "")[:10]


def calc_deal(conn, deal: dict, shares: list[dict]) -> dict:
    """Полный расчёт одной сделки. Никогда не бросает наружу: проблемы кладёт в `errors` (расчёт заблокирован)."""
    out: dict[str, Any] = {"errors": [], "income": None, "expense": None, "delta": None, "participants": [], "date": None}
    on = max(deal.get("start") or "", deal.get("end") or "") or ""
    out["date"] = on
    if not on:
        out["errors"].append("не заполнены даты работ сделки — не определить дату оказания услуги")
        return out
    if deal.get("rate_override") is None and not (deal.get("sum_z") or 0) > 0:
        out["errors"].append("не заполнена сумма заказчика (поле «Сумма» и часы × ставка пусты) — расчёт невозможен")
        return out
    try:
        for side, key in (("income", "z"), ("expense", "i")):
            total = deal[f"sum_{key}"]
            form = deal[f"form_{key}"]
            org = deal[f"org_{key}"]
            if form not in KNOWN_FORMS:
                raise Blocked(f"форма оплаты «{form or 'не указана'}» ({'заказчика' if key == 'z' else 'исполнителя'}) не из справочника ({', '.join(sorted(KNOWN_FORMS))}) — исправьте в сделке")
            no_tax = (org or "").strip() in NO_TAX_ORGS
            vat = 0.0 if no_tax else vat_part(total, form)
            rate = 0.0 if (no_tax or form in NO_TAX_FORMS) else tax_rate(conn, org, on)
            out[side] = {"org": org, "form": form, "total": r2(total), "vat": vat, "rate": rate,
                         "np": 0.0 if no_tax else profit_tax(total, vat, rate, form)}
        inc, exp = out["income"], out["expense"]
        out["delta"] = r2((inc["total"] - inc["vat"] - inc["np"]) - (exp["total"] - exp["vat"] - exp["np"]))
    except Blocked as e:
        out["errors"].append(str(e))
        return out
    total_share = round(sum(s["share"] for s in shares), 2)
    if not shares:
        out["errors"].append("не указаны менеджеры сделки")
        return out
    ids = [s["manager_id"] for s in shares]
    if len(ids) != len(set(ids)):
        out["errors"].append("один и тот же менеджер указан в сделке дважды — повторное включение не допускается")
    if total_share != 1.0:
        out["errors"].append(f"сумма долей {total_share:.2f}, должна быть строго 1,00 — запись блокируется")
    zp_sum = dm_sum = 0.0
    for s in shares:
        row = {"manager_id": s["manager_id"], "name": s["name"], "share": s["share"], "delta": r2(out["delta"] * s["share"]),
               "rate": None, "source": None, "zp": None, "error": None}
        try:
            if deal.get("rate_override") is not None:      # строка загружена из Excel: ставка стоит в самой строке файла
                mine = s["manager_id"] == deal.get("rate_manager")
                row["rate"], row["source"] = (deal["rate_override"], "из Excel (ставка в строке файла)") if mine else (0.0, "чужая доля в строке Excel, не считается")
            else:
                row["rate"], row["source"] = pick_rate(conn, s["manager_id"], s["name"], deal.get("inn_z", ""), on)
            row["zp"] = r2(row["delta"] * row["rate"] / 100)
            zp_sum += row["zp"]
        except Blocked as e:
            row["error"] = str(e)
            out["errors"].append(str(e))
        dm_sum += row["delta"]
        out["participants"].append(row)
    out["total_delta_m"], out["total_zp"] = r2(dm_sum), (r2(zp_sum) if not any(p["error"] for p in out["participants"]) else None)
    return out


# ───────────────────────── чтение сделки из Synergy ─────────────────────────

def _client(settings: Settings) -> SynergyClient:
    return SynergyClient(base_url=settings.synergy_url, token=settings.synergy_api_token, timeout_sec=30.0,
                         min_interval_sec=settings.synergy_min_interval_sec, retries=settings.synergy_retries)


def _person(a: dict) -> str:
    n = " ".join(x for x in (a.get("last-name"), a.get("first-name")) if x).strip()
    return n or str(a.get("as-string") or "")


def _user(cl: SynergyClient, conn, uid: str) -> str:
    row = conn.execute("SELECT name FROM uat_people WHERE id=?", (uid,)).fetchone()
    if row:
        return row["name"]
    name = _person((cl.get(f"users/{uid}").get("data") or {}).get("attributes") or {}) or f"пользователь {uid}"
    conn.execute("INSERT OR REPLACE INTO uat_people (id, name) VALUES (?,?)", (uid, name))
    return name


def _company_name(cl: SynergyClient, conn, cid: Any) -> str:
    cid = str(cid or "").strip()
    if not cid.isdigit():
        return ""
    row = conn.execute("SELECT v FROM uat_meta WHERE k=?", (f"company:{cid}",)).fetchone()
    if row:
        return row["v"]
    try:
        name = ((cl.get(f"companies/{cid}").get("data") or {}).get("attributes") or {}).get("name") or ""
    except Exception:  # noqa: BLE001
        return ""
    conn.execute("INSERT OR REPLACE INTO uat_meta (k, v) VALUES (?,?)", (f"company:{cid}", name))
    return name


def parse_ref(ref: str) -> str | None:
    m = re.search(r"deals/(\d+)", ref) or re.fullmatch(r"\s*(\d{5,9})\s*", ref)
    return m.group(1) if m else None


def load_deal(cl: SynergyClient, conn, deal_id: str) -> dict:
    """Читает сделку и сохраняет в uat_deals; новым сделкам ставит долю 1,00 ответственному и 0,00 соисполнителям."""
    r = cl.get(f"deals/{deal_id}", include="company,responsible,stage")
    d = r.get("data") or {}
    a = d.get("attributes") or {}
    cu = a.get("customs") or {}
    inc = {x["type"] + x["id"]: x for x in r.get("included") or []}
    comp = ((d.get("relationships") or {}).get("company") or {}).get("data") or {}
    cname = (inc.get(f"{comp.get('type')}{comp.get('id')}") or {}).get("attributes", {}).get("name") or ""
    resp = str((((d.get("relationships") or {}).get("responsible") or {}).get("data") or {}).get("id") or "")
    hz, rz = _num(cu.get(F["hours_z"])), _num(cu.get(F["rate_z"]))
    hi, ri = _num(cu.get(F["hours_i"])), _num(cu.get(F["rate_i"]))
    deal = {
        "id": str(deal_id), "number": a.get("number"), "customer": cname, "inn_z": str(cu.get(F["inn_z"]) or "").strip(),
        "sum_z": _num(cu.get(F["sum_z"])) or hz * rz, "org_z": _first(cu.get(F["org_z"])), "form_z": _first(cu.get(F["form_z"])),
        "sum_i": _num(cu.get(F["sum_i"])) or hi * ri, "org_i": _first(cu.get(F["org_i"])), "form_i": _first(cu.get(F["form_i"])),
        "hours_z": hz, "rate_z": rz, "hours_i": hi, "rate_i": ri,
        "start": _d(cu.get(F["start"])), "end": _d(cu.get(F["end"])), "responsible": resp,
        "realiz_no": str(cu.get("custom-26749") or "").strip(), "realiz_date": _d(cu.get("custom-26750")),
        "paid_sum": _num(cu.get("custom-30778")), "exec_inn": str(cu.get("custom-16357") or "").strip(), "cond_pct": cu.get("custom-1184"),
        "stage": str((((d.get("relationships") or {}).get("stage") or {}).get("data") or {}).get("id") or ""),
        "exec_name": _company_name(cl, conn, cu.get("custom-98")),
    }
    perf = []
    try:
        perf = [str(p["id"]) for p in cl.get(f"deals/{deal_id}/performers").get("data") or []]
    except Exception as e:  # noqa: BLE001
        logger.info("УАТ-Тест: соисполнители сделки %s не прочитаны (%s)", deal_id, e)
    deal["performers"] = perf
    deal["people"] = ([resp] if resp else []) + [p for p in perf if p != resp]
    conn.execute("INSERT OR REPLACE INTO uat_deals (deal_id, number, data, loaded_at) VALUES (?,?,?,?)",
                 (str(deal_id), str(a.get("number") or ""), json.dumps(deal, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")))
    people = ([resp] if resp else []) + [p for p in perf if p != resp]
    for uid in people:
        _user(cl, conn, uid)
    if not conn.execute("SELECT 1 FROM uat_shares WHERE deal_id=?", (str(deal_id),)).fetchone():
        for i, uid in enumerate(people):
            conn.execute("INSERT INTO uat_shares (deal_id, manager_id, share) VALUES (?,?,?)", (str(deal_id), uid, 1.0 if i == 0 else 0.0))
    else:   # доли уже распределены финансистом: нового менеджера из CRM добавляем с 0,00, прежние не трогаем (расхождение покажет замечание)
        have = {r["manager_id"] for r in conn.execute("SELECT manager_id FROM uat_shares WHERE deal_id=?", (str(deal_id),)).fetchall()}
        for uid in people:
            if uid not in have:
                conn.execute("INSERT INTO uat_shares (deal_id, manager_id, share) VALUES (?,?,0.0)", (str(deal_id), uid))
    conn.commit()
    return deal


def _shares(conn, deal_id: str) -> list[dict]:
    return [{"manager_id": r["manager_id"], "name": r["name"] or f"пользователь {r['manager_id']}", "share": r["share"]}
            for r in conn.execute("SELECT s.manager_id, s.share, p.name FROM uat_shares s LEFT JOIN uat_people p ON p.id=s.manager_id "
                                  "WHERE s.deal_id=? ORDER BY s.rowid", (deal_id,)).fetchall()]


# ───────────────────────── страницы и API ─────────────────────────

def _who(body: dict) -> str:
    return str(body.get("who") or "").strip()[:60] or "не указано"



def current_user(request: Request, conn=None) -> dict:
    """Кто вошёл. Логин приходит от nginx в заголовке X-Remote-User (он же сам проверил пароль; заголовок клиента nginx затирает).
    Заголовка нет — это локальный вызов с сервера (тесты, скрипты): права владельца, имя берётся из запроса."""
    login = (request.headers.get("x-remote-user") or "").strip()
    if not login:
        return {"login": "", "name": "", "role": "owner", "local": True}
    conn = conn or _db(request.app.state.settings)
    row = conn.execute("SELECT name, role FROM uat_users WHERE login=?", (login,)).fetchone()
    if not row:
        return {"login": login, "name": login, "role": "viewer", "local": False}
    return {"login": login, "name": row["name"] or login, "role": row["role"] if row["role"] in ROLES else "viewer", "local": False}


async def guard(request: Request) -> None:
    """Все запросы на запись — только владельцу и финансовому менеджеру. Имя в журнале берётся из логина, а не из того, что прислала страница."""
    if request.method == "GET":
        return
    me = current_user(request)
    if me["role"] not in WRITERS:
        raise HTTPException(status_code=403, detail=f"у роли «{ROLES.get(me['role'], me['role'])}» нет права менять данные расчёта ЗП")
    if not me["local"]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return
        if isinstance(body, dict):
            body["who"] = f"{me['name']} ({me['login']})"      # request.json() кэшируется: обработчик увидит уже это имя


router.dependencies.append(Depends(guard))      # все ручки ниже: запись — только владельцу и финансовому менеджеру


@router.get("/uat-test", response_class=HTMLResponse)
def page(request: Request):
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return TEMPLATES.TemplateResponse("uat_test.html", {"request": request, "base": base})


def _reg(conn, table: str) -> list[dict]:
    return [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE deleted=0 ORDER BY start DESC, id DESC").fetchall()]


@router.get("/uat-test/api/me")
def api_me(request: Request):
    conn = _db(request.app.state.settings)
    me = current_user(request, conn)
    meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM uat_meta WHERE k IN ('onec_loaded_at','onec_rcpt_until')").fetchall()}
    try:
        pay = (conn.execute("SELECT MAX(updated_at) FROM pay_cache").fetchone() or [None])[0]
    except sqlite3.Error:
        pay = None
    users = [dict(r) for r in conn.execute("SELECT login, name, role FROM uat_users ORDER BY login").fetchall()] if me["role"] == "owner" else []
    return {"login": me["login"], "name": me["name"], "role": me["role"], "role_name": ROLES.get(me["role"], me["role"]), "local": me["local"],
            "can_write": me["role"] in WRITERS, "onec_loaded_at": meta.get("onec_loaded_at"), "onec_until": meta.get("onec_rcpt_until"), "last_payment_change": pay,
            "users": users, "roles": ROLES}


@router.get("/uat-test/api/state")
def api_state(request: Request):
    conn = _db(request.app.state.settings)
    deals = []
    for r in conn.execute("SELECT * FROM uat_deals ORDER BY loaded_at DESC").fetchall():
        deal = json.loads(r["data"])
        res = calc_deal(conn, deal, _shares(conn, r["deal_id"]))
        deals.append({"deal": deal, "calc": res, "shares": _shares(conn, r["deal_id"])})
    people = [dict(r) for r in conn.execute("SELECT id, name FROM uat_people ORDER BY name").fetchall()]
    return {"deals": deals, "people": people, "groups": list(GROUPS), "orgs": sorted(GROUP_NAMES),
            "tax": _reg(conn, "uat_tax"), "mgr": _reg(conn, "uat_mgr"), "cz": _reg(conn, "uat_cz"),
            "vat": VAT_PCT}


@router.post("/uat-test/api/deals/add")
async def api_add(request: Request):
    body = await request.json()
    settings: Settings = request.app.state.settings
    conn = _db(settings)
    cl = _client(settings)
    done, bad = [], []
    for ref in str(body.get("refs") or "").replace(",", "\n").split():
        did = parse_ref(ref)
        if not did:
            bad.append(f"{ref}: не похоже на ссылку или номер записи сделки")
            continue
        try:
            d = load_deal(cl, conn, did)
            done.append(d["number"])
        except Exception as e:  # noqa: BLE001
            bad.append(f"{ref}: {str(e)[:80]}")
    _log(conn, _who(body), "загружены сделки", None, done)
    conn.commit()
    return {"ok": True, "added": done, "errors": bad}


@router.post("/uat-test/api/deals/seed")
async def api_seed(request: Request):
    """Берёт последние закрытые периоды из таблицы period_closings (их уже запомнил сторож)."""
    body = await request.json()
    n = max(1, min(int(body.get("n") or 10), 25))
    settings: Settings = request.app.state.settings
    conn = _db(settings)
    cl = _client(settings)
    ids = [r[0] for r in conn.execute("SELECT deal_id FROM period_closings ORDER BY created_at DESC LIMIT 200").fetchall()
           if not conn.execute("SELECT 1 FROM uat_deals WHERE deal_id=?", (r[0],)).fetchone()][:n]
    done, bad = [], []
    for did in ids:
        try:
            done.append(load_deal(cl, conn, str(did))["number"])
        except Exception as e:  # noqa: BLE001
            bad.append(f"{did}: {str(e)[:80]}")
    return {"ok": True, "added": done, "errors": bad}


@router.post("/uat-test/api/deals/remove")
async def api_remove(request: Request):
    body = await request.json()
    conn = _db(request.app.state.settings)
    did = str(body.get("deal_id") or "")
    conn.execute("DELETE FROM uat_deals WHERE deal_id=?", (did,))
    conn.execute("DELETE FROM uat_shares WHERE deal_id=?", (did,))
    _log(conn, _who(body), "сделка убрана из теста", did, None)
    conn.commit()
    return {"ok": True}


@router.post("/uat-test/api/shares")
async def api_shares(request: Request):
    body = await request.json()
    conn = _db(request.app.state.settings)
    did = str(body.get("deal_id") or "")
    raw = body.get("shares") or []
    if not raw:
        return JSONResponse({"ok": False, "error": "пустой список менеджеров"}, status_code=400)
    ids = [str(x["manager_id"]) for x in raw]
    if len(ids) != len(set(ids)):
        return JSONResponse({"ok": False, "error": "один менеджер указан дважды — повторное включение не допускается"}, status_code=400)
    if any(abs(float(x["share"]) * 100 - round(float(x["share"]) * 100)) > 1e-6 for x in raw):
        return JSONResponse({"ok": False, "error": "доля — число не более чем с двумя знаками после запятой (например, 0,35)"}, status_code=400)
    if not str(body.get("why") or "").strip():
        return JSONResponse({"ok": False, "error": "укажите основание изменения долей — оно попадает в журнал"}, status_code=400)
    new = {str(x["manager_id"]): round(float(x["share"]), 2) for x in raw}
    total = round(sum(new.values()), 2)
    if total != 1.0:
        return JSONResponse({"ok": False, "error": f"сумма долей {total:.2f}, должна быть строго 1,00 — запись блокируется"}, status_code=400)
    old = {r["manager_id"]: r["share"] for r in conn.execute("SELECT manager_id, share FROM uat_shares WHERE deal_id=?", (did,)).fetchall()}
    conn.execute("DELETE FROM uat_shares WHERE deal_id=?", (did,))
    for mid, sh in new.items():
        conn.execute("INSERT INTO uat_shares (deal_id, manager_id, share) VALUES (?,?,?)", (did, mid, sh))
    _log(conn, _who(body), f"доли сделки {did}", old, new, str(body.get("why") or ""))
    conn.commit()
    return {"ok": True}


@router.post("/uat-test/api/person")
async def api_person(request: Request):
    """Добавить сотрудника (по номеру пользователя Synergy) в список для долей и ставок."""
    body = await request.json()
    settings: Settings = request.app.state.settings
    conn = _db(settings)
    uid = re.sub(r"\D", "", str(body.get("id") or ""))
    if not uid:
        return JSONResponse({"ok": False, "error": "нужен номер пользователя Synergy"}, status_code=400)
    try:
        name = _user(_client(settings), conn, uid)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"не найден: {str(e)[:80]}"}, status_code=400)
    conn.commit()
    return {"ok": True, "name": name}


def _check_start(start: str) -> str | None:
    try:
        d = date.fromisoformat(start)
    except ValueError:
        return "дата начала действия не распознана"
    if d.day != 1:
        return "изменения действуют только с 1-го числа месяца: дата начала должна быть первым числом"
    return None


@router.post("/uat-test/api/register")
async def api_register(request: Request):
    body = await request.json()
    conn = _db(request.app.state.settings)
    kind = body.get("kind")
    start = str(body.get("start") or "")
    err = _check_start(start)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    try:
        rate = float(str(body.get("rate")).replace(",", "."))
    except ValueError:
        return JSONResponse({"ok": False, "error": "ставка — число"}, status_code=400)
    note = str(body.get("note") or "")[:200]
    if kind == "tax":
        org = str(body.get("org") or "").strip()
        if not org:
            return JSONResponse({"ok": False, "error": "укажите организацию"}, status_code=400)
        if conn.execute("SELECT 1 FROM uat_tax WHERE deleted=0 AND org=? AND start=?", (org, start)).fetchone():
            return JSONResponse({"ok": False, "error": "на эту дату запись уже есть"}, status_code=400)
        conn.execute("INSERT INTO uat_tax (org, rate, start, note) VALUES (?,?,?,?)", (org, rate, start, note))
    elif kind == "mgr":
        mid, grp = str(body.get("manager_id") or ""), str(body.get("grp") or "")
        if not mid or grp not in GROUPS:
            return JSONResponse({"ok": False, "error": "выберите менеджера и группу ЦЗ"}, status_code=400)
        if conn.execute("SELECT 1 FROM uat_mgr WHERE deleted=0 AND manager_id=? AND start=?", (mid, start)).fetchone():
            return JSONResponse({"ok": False, "error": "на эту дату запись менеджера уже есть"}, status_code=400)
        conn.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start, note) VALUES (?,?,?,?,?)", (mid, grp, rate, start, note))
    elif kind == "cz":
        inn = re.sub(r"\D", "", str(body.get("inn") or ""))
        st, subj = str(body.get("subj_type") or ""), str(body.get("subject") or "")
        if not inn or st not in ("group", "user") or not subj or (st == "group" and subj not in GROUPS):
            return JSONResponse({"ok": False, "error": "нужны ИНН заказчика и ровно одно значение: группа ЦЗ или менеджер"}, status_code=400)
        if conn.execute("SELECT 1 FROM uat_cz WHERE deleted=0 AND inn=? AND subj_type=? AND subject=? AND start=?", (inn, st, subj, start)).fetchone():
            return JSONResponse({"ok": False, "error": "дубль: для этого заказчика, группы/менеджера и даты запись уже есть"}, status_code=400)
        conn.execute("INSERT INTO uat_cz (inn, name, subj_type, subject, rate, start, note) VALUES (?,?,?,?,?,?,?)",
                     (inn, str(body.get("name") or "")[:80], st, subj, rate, start, note))
    else:
        return JSONResponse({"ok": False, "error": "неизвестный регистр"}, status_code=400)
    _log(conn, _who(body), f"регистр {kind}: новая запись", None, {k: v for k, v in body.items() if k != "who"})
    conn.commit()
    return {"ok": True}


@router.post("/uat-test/api/register/delete")
async def api_register_delete(request: Request):
    body = await request.json()
    conn = _db(request.app.state.settings)
    table = {"tax": "uat_tax", "mgr": "uat_mgr", "cz": "uat_cz"}.get(body.get("kind"))
    if not table:
        return JSONResponse({"ok": False, "error": "неизвестный регистр"}, status_code=400)
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (int(body.get("id") or 0),)).fetchone()
    if not row:
        return JSONResponse({"ok": False, "error": "запись не найдена"}, status_code=404)
    conn.execute(f"UPDATE {table} SET deleted=1 WHERE id=?", (row["id"],))
    _log(conn, _who(body), f"регистр {body.get('kind')}: запись удалена", dict(row), None, str(body.get("why") or ""))
    conn.commit()
    return {"ok": True}


@router.get("/uat-test/api/log")
def api_log(request: Request):
    conn = _db(request.app.state.settings)
    return [dict(r) for r in conn.execute("SELECT * FROM uat_log ORDER BY id DESC LIMIT 200").fetchall()]


# ───────────────────────── загрузка отчёта из Excel для сверки ─────────────────────────

_ORG = {"СК": "СК Техноресурс", "АВ": "Автолайн", "ТР": "Техноресурс", "МТР": "Техноресурс", "БС": "БС"}


def _org_for(code: Any, form: Any) -> str:
    """Код ЮЛ из Excel → наша организация. Пустой код при безналичной форме в Excel считается как СК (НДС 22%, налог на прибыль 20%)."""
    org = _ORG.get(str(code or "").strip())
    if org:
        return org
    return "СК Техноресурс" if str(form or "") in ("БН", "БН с НДС", "БН без НДС") else ""


def import_excel_report(conn, label: str, manager_id: str, manager_name: str, rows: list[dict], svod: dict) -> int:
    """Кладёт строки месячного листа ЗП (Excel) как сделки для сверки: каждая — сумма заказчика, сумма исполнителя, ставка и ЗП из файла."""
    conn.execute("DELETE FROM uat_deals WHERE deal_id LIKE ?", (f"xl:{label}:%",))
    conn.execute("DELETE FROM uat_shares WHERE deal_id LIKE ?", (f"xl:{label}:%",))
    conn.execute("INSERT OR REPLACE INTO uat_people (id, name) VALUES (?,?)", (manager_id, manager_name))
    conn.execute("INSERT OR REPLACE INTO uat_people (id, name) VALUES (?,?)", ("xl-other", "Другие менеджеры (доля в Excel)"))
    n = 0
    for i, r in enumerate(rows, start=1):
        if not r.get("E") and not r.get("L"):
            continue
        share = r.get("AG")
        share = 1.0 if share in (None, "") else float(share)
        inn = str(r.get("F") or "").strip()
        deal = {"id": f"xl:{label}:{i}", "number": f"Excel, строка {i + 1}", "customer": str(r.get("E") or "").strip(),
                "inn_z": "" if inn in ("-", "") else inn, "sum_z": float(r.get("L") or 0), "form_z": str(r.get("J") or ""),
                "org_z": _org_for(r.get("I"), r.get("J")), "sum_i": float(r.get("X") or 0), "form_i": str(r.get("V") or ""),
                "org_i": _org_for(r.get("U"), r.get("V")), "start": _d(r.get("A")), "end": _d(r.get("B")) or _d(r.get("A")),
                "responsible": manager_id, "performers": [], "rate_override": float(r.get("AD") or 0) * 100, "rate_manager": manager_id,
                "month": label.split("-", 1)[1] if "-" in label else "", "realiz_no": str(r.get("AJ") or ""), "realiz_date": "",
                "exec_name": str(r.get("Q") or ""), "exec_inn": str(r.get("R") or "").strip(), "exec_doc": str(r.get("AK") or ""),
                "paid_sum": None, "in_excel_report": True, "svod_manager": manager_name,
                "excel": {"delta": r.get("AC"), "zp": r.get("AE"), "pay": r.get("AI"), "note": r.get("AL"), "others": r.get("AH"),
                          "equipment": r.get("D"), "label": label}}
        conn.execute("INSERT INTO uat_deals (deal_id, number, data, loaded_at) VALUES (?,?,?,?)",
                     (deal["id"], deal["number"], json.dumps(deal, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")))
        conn.execute("INSERT INTO uat_shares (deal_id, manager_id, share) VALUES (?,?,?)", (deal["id"], manager_id, share))
        if round(1.0 - share, 2) != 0:
            conn.execute("INSERT INTO uat_shares (deal_id, manager_id, share) VALUES (?,?,?)", (deal["id"], "xl-other", round(1.0 - share, 2)))
        n += 1
    svod = dict(svod, _manager_id=manager_id, _manager_name=manager_name, _month=label.split("-", 1)[1] if "-" in label else "")
    conn.execute("INSERT OR REPLACE INTO uat_meta (k, v) VALUES (?,?)", (f"svod:{label}", json.dumps(svod, ensure_ascii=False)))
    _log(conn, "импорт", f"загружен отчёт Excel {label}", None, {"строк": n})
    conn.commit()
    return n


@router.get("/uat-test/api/compare")
def api_compare(request: Request):
    """Сверка: строки, загруженные из Excel, против нашего расчёта."""
    conn = _db(request.app.state.settings)
    out = []
    for r in conn.execute("SELECT * FROM uat_meta WHERE k LIKE 'svod:%'").fetchall():
        label = r["k"][5:]
        svod = json.loads(r["v"])
        lines, tot = [], {"xl_delta": 0.0, "my_delta": 0.0, "xl_zp": 0.0, "my_zp": 0.0}
        for d in conn.execute("SELECT * FROM uat_deals WHERE deal_id LIKE ? ORDER BY rowid", (f"xl:{label}:%",)).fetchall():
            deal = json.loads(d["data"])
            sh = _shares(conn, d["deal_id"])
            c = calc_deal(conn, deal, sh)
            me = next((p for p in c["participants"] if p["manager_id"] == deal["rate_manager"]), None)
            xl = deal["excel"]
            my_d, my_z = (me["delta"] if me else None), (me["zp"] if me else None)
            lines.append({"row": deal["number"], "customer": deal["customer"], "equipment": xl["equipment"], "date": deal["start"], "share": me["share"] if me else None,
                          "rate": deal["rate_override"], "xl_delta": xl["delta"], "my_delta": my_d, "xl_zp": xl["zp"], "my_zp": my_z,
                          "pay": xl["pay"], "note": xl["note"], "errors": c["errors"]})
            for k, v in (("xl_delta", xl["delta"]), ("my_delta", my_d), ("xl_zp", xl["zp"]), ("my_zp", my_z)):
                tot[k] += float(v or 0)
        out.append({"label": label, "lines": lines, "total": {k: r2(v) for k, v in tot.items()}, "svod": svod})
    return out


# ───────────────────────── реестр, ведомость, оценка, проверка финотдела ─────────────────────────

LOW_MARGIN_PCT = 5.0       # допущение: дельта меньше 5% выручки — «тонкая» сделка (порог правится здесь)
HIGH_RATE_PCT = 30.0       # ставка выше — на внимание
CONCENTRATION_PCT = 40.0   # один заказчик/исполнитель даёт больше этой доли дельты
NO_DOC = {"", "-", "нет", "без исполнителя"}


# ---------------------------------------------------------------- данные 1С (реализации и поступления), только чтение
def _norm_name(x: str) -> set[str]:
    x = re.sub(r'[«»"\'().,]', " ", (x or "").lower())
    return {t for t in x.split() if t not in ("ооо", "ао", "зао", "оао", "пао", "ип", "общество", "с", "огр", "ответственностью")}


def store_1c(conn, real: list[dict], incoming: list[dict], until: str = "") -> dict:
    """Сохраняет выгрузку 1С: реализации по номерам (все документы с таким номером) и оплаты покупателей с расшифровкой.
    Поступления дописываются (по ключу документа 1С), а не заменяются: выгрузка идёт кусками за последние дни, старые остаются."""
    n_real = n_rc = 0
    for r in real:
        conn.execute("INSERT OR REPLACE INTO uat_1c (kind, key, data) VALUES ('real', ?, ?)", (r["want"], json.dumps(r["docs"], ensure_ascii=False)))
        n_real += len(r["docs"])
    for x in incoming:
        if x.get("kind") != "ОплатаПокупателя":
            continue
        conn.execute("INSERT OR REPLACE INTO uat_1c (kind, key, data) VALUES ('rcpt', ?, ?)", (x["ref"], json.dumps(x, ensure_ascii=False)))
        n_rc += 1
    conn.execute("INSERT OR REPLACE INTO uat_meta (k, v) VALUES ('onec_loaded_at', ?)", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
    if until:
        conn.execute("INSERT OR REPLACE INTO uat_meta (k, v) VALUES ('onec_rcpt_until', ?)", (until,))
    conn.commit()
    return {"real_docs": n_real, "receipts": n_rc}


def onec_numbers(conn) -> list[str]:
    out = set()
    for (data,) in conn.execute("SELECT data FROM uat_deals").fetchall():
        n = str(json.loads(data).get("realiz_no") or "").strip()
        if n and n.lower() not in NO_DOC and re.search(r"[A-Za-zА-Яа-я]{1,4}[-\s]?\d", n):
            out.add(n)
    return sorted(out)


def onec_inn_request(conn) -> list[dict]:
    """ИНН заказчиков сделок без номера реализации — по ним выгрузка из 1С ищет реализации сама (с самой ранней даты работ минус запас)."""
    need: dict[str, str] = {}
    for (data,) in conn.execute("SELECT data FROM uat_deals").fetchall():
        d = json.loads(data)
        no = str(d.get("realiz_no") or "").strip()
        inn = (d.get("inn_z") or "").strip()
        if inn and (not no or no.lower() in NO_DOC):
            ref = d.get("start") or d.get("end") or ""
            since = (datetime.strptime(ref[:10], "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d") if ref[:10] else "2026-09-01"
            need[inn] = min(need.get(inn, since), since)
    return [{"inn": k, "since": max(v, "2026-06-01")} for k, v in sorted(need.items())]


def store_real_inn(conn, items: list[dict]) -> dict:
    n = 0
    for it in items:
        conn.execute("INSERT OR REPLACE INTO uat_1c (kind, key, data) VALUES ('realinn', ?, ?)", (it["inn"], json.dumps(it["docs"], ensure_ascii=False)))
        n += len(it["docs"])
    conn.commit()
    return {"inns": len(items), "docs": n}


_RC_CACHE: dict = {}      # последняя прочитанная выгрузка: (соединение, отпечаток, поступления). Соединение держим, чтобы «то же» не путалось с другим


def _receipts(conn) -> list[dict]:
    st = conn.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM uat_1c WHERE kind='rcpt'").fetchone()
    stamp = (conn.execute("SELECT v FROM uat_meta WHERE k='onec_loaded_at'").fetchone() or [None])[0], st[0], st[1]
    hit = _RC_CACHE.get("last")
    if not hit or hit[0] is not conn or hit[1] != stamp:        # разбираем JSON один раз на запрос, а не на каждую сделку
        hit = (conn, stamp, [json.loads(r["data"]) for r in conn.execute("SELECT data FROM uat_1c WHERE kind='rcpt'").fetchall()])
        _RC_CACHE["last"] = hit
    return hit[2]


def _days(a: str, b: str) -> int | None:
    try:
        return (datetime.strptime(a[:10], "%Y-%m-%d") - datetime.strptime(b[:10], "%Y-%m-%d")).days
    except (ValueError, TypeError):
        return None


def _same_num(a: str, b: str) -> bool:
    k = str.maketrans("CАВЕКМНОРСТХ", "САВЕКМНОРСТХ")   # латиница → кириллица, чтобы СКБП и CКБП считались одним номером
    return (a or "").strip().translate(k).lower() == (b or "").strip().translate(k).lower()


def _prepayments(conn, doc: dict, need: float) -> list[dict]:
    """Предоплата и оплата без привязки к реализации. Бухгалтер часто не привязывает платёж к реализации: аванс приходит до неё, а строка
    платежа остаётся без документа расчётов. Берём платежи того же плательщика (ИНН) на ту же нашу организацию, у которых НИ ОДНА строка
    не привязана к реализации, в окне −90…+60 дней от даты реализации, и ищем один или (до трёх) платежей, дающих ровно недостающую сумму."""
    inn, org = (doc.get("inn") or "").strip(), (doc.get("org") or "").strip().lower()
    cand = []
    for x in _receipts(conn):
        if (x.get("inn") or "").strip() != inn or (x.get("org") or "").strip().lower() != org:
            continue
        if any(ln.get("rel") for ln in x.get("lines") or []):
            continue
        dd = _days(str(x["date"])[:10], doc["date"])
        if dd is None or not -90 <= dd <= 60:
            continue
        cand.append((abs(dd), x))
    cand = [x for _, x in sorted(cand, key=lambda t: t[0])][:12]
    from itertools import combinations
    for n in (1, 2, 3):
        for combo in combinations(cand, n):
            if abs(sum(float(x["amount"] or 0) for x in combo) - need) <= 1:
                return [{"number": x["number"], "date": str(x["date"])[:10], "sum": x["amount"], "total": x["amount"], "payer": x.get("counterparty"),
                         "inn": x.get("inn"), "org": x.get("org"), "pp": x.get("pp_number"), "invoice": x.get("invoice_number"),
                         "by": "предоплата: по плательщику и сумме (строка платежа не привязана к реализации)"} for x in combo]
    return []


def onec_for_deal(conn, d: dict) -> dict | None:
    """Реализация и поступления 1С по сделке. Сначала по номеру реализации из сделки; номер в 1С повторяется по годам, поэтому из документов с
    таким номером берём тот, что совпал по ИНН/названию заказчика и стоит рядом по дате. Если номера в сделке нет (или по нему ничего не
    подошло) — подбираем документ по ИНН заказчика, сумме и датам (15.12.2026), см. _find_by_inn."""
    no = str(d.get("realiz_no") or "").strip()
    by_no = _by_number(conn, d, no) if no and no.lower() not in NO_DOC else None
    if by_no and by_no.get("found"):
        return _onec_result(conn, by_no["doc"], by_no["matched_by"])
    auto = _find_by_inn(conn, d)
    if auto and auto.get("found"):
        return _onec_result(conn, auto["doc"], auto["matched_by"], auto=True)
    if by_no:
        return {"found": False, "number": no, "note": by_no["note"]}
    if auto:
        return {"found": False, "number": "", "note": auto["note"], "auto": True}
    return None


def _by_number(conn, d: dict, no: str) -> dict | None:
    row = conn.execute("SELECT data FROM uat_1c WHERE kind='real' AND key=?", (no,)).fetchone()
    if not row:
        return None
    ref_date = d.get("realiz_date") or d.get("start") or d.get("end") or ""
    want_inn = (d.get("inn_z") or "").strip()
    want_name = _norm_name(d.get("customer") or "")
    best, best_score = None, -1
    for doc in json.loads(row["data"]):
        score = 0
        if want_inn and doc.get("inn") == want_inn:
            score += 10
        elif want_name and _norm_name(doc.get("cp")) and (want_name & _norm_name(doc["cp"])):
            score += 6
        dd = _days(doc.get("date") or "", ref_date) if ref_date else None
        if dd is not None and -45 <= dd <= 120:
            score += 3
        if score > best_score:
            best, best_score = doc, score
    if not best or best_score < 6:
        return {"found": False, "note": "в 1С есть документы с таким номером, но заказчик/дата не совпали"}
    return {"found": True, "doc": best, "matched_by": "ИНН" if want_inn and best.get("inn") == want_inn else "название заказчика"}


REAL_BEFORE, REAL_AFTER = 10, 75     # окно даты реализации вокруг конца работ (или начала), дней: акт обычно выставляют после работ


def _find_by_inn(conn, d: dict) -> dict | None:
    """Документ реализации без номера в сделке: ИНН заказчика + сумма + дата рядом с работами (+ наша организация, если известна).
    Подходит ровно один — берём; несколько — не угадываем, называем кандидатов; ни одного — не нашли."""
    inn, sum_z = (d.get("inn_z") or "").strip(), float(d.get("sum_z") or 0)
    if not inn or sum_z <= 0:
        return None
    row = conn.execute("SELECT data FROM uat_1c WHERE kind='realinn' AND key=?", (inn,)).fetchone()
    if not row:
        return None
    ref = d.get("end") or d.get("start") or ""
    cands = []
    for doc in json.loads(row["data"]):
        if abs(float(doc.get("amount") or 0) - sum_z) > AMOUNT_TOL:
            continue
        dd = _days(doc.get("date") or "", ref) if ref else None
        if ref and (dd is None or not -REAL_BEFORE <= dd <= REAL_AFTER):    # _days(a, b) = a − b: реализация позже конца работ → dd > 0
            continue
        org = _org_from_1c(doc.get("org") or "")
        if d.get("org_z") and org and str(d["org_z"]).strip().lower() != org.lower():
            continue
        cands.append(doc)
    if not cands:
        return {"found": False, "note": f"по ИНН {inn} в 1С нет реализации на сумму {money(sum_z)} около дат работ"}
    if len(cands) > 1:
        return {"found": False, "note": "по ИНН и сумме подходят несколько реализаций: " + ", ".join(f"{c['number']} от {c['date']}" for c in cands[:4]) + " — укажите номер в сделке"}
    return {"found": True, "doc": cands[0], "matched_by": "ИНН, сумма и дата (номер в сделке не указан)"}


def _onec_result(conn, best: dict, matched_by: str, auto: bool = False) -> dict:
    rc = []
    for x in _receipts(conn):
        for ln in x.get("lines") or []:
            if ln.get("rel") and _same_num(ln["rel"], best["number"]) and ln.get("rel_date") == best["date"]:
                rc.append({"number": x["number"], "date": str(x["date"])[:10], "sum": ln.get("sum"), "total": x["amount"], "payer": x.get("counterparty"),
                           "inn": x.get("inn"), "org": x.get("org"), "pp": x.get("pp_number"), "invoice": ln.get("inv")})
    paid = round(sum(float(r["sum"] or 0) for r in rc), 2)
    amount = float(best.get("amount") or 0)
    if amount and paid < amount - 1:
        pre = _prepayments(conn, best, round(amount - paid, 2))
        if pre:
            rc += pre
            paid = round(sum(float(r["sum"] or 0) for r in rc), 2)
    return {"found": True, "number": best["number"], "date": best["date"], "amount": best["amount"], "posted": best["posted"], "org": best["org"],
            "cp": best["cp"], "inn": best["inn"], "lines": best.get("lines") or [], "receipts": rc, "paid": paid,
            "matched_by": matched_by, "auto": auto}






def store_executors(conn, items: list[dict]) -> dict:
    """Документы исполнителей из 1С: «Поступление товаров и услуг» по номерам и банковские списания исполнителю."""
    n_doc = n_pay = 0
    for it in items:
        conn.execute("INSERT OR REPLACE INTO uat_1c (kind, key, data) VALUES ('exec', ?, ?)", (it["inn"], json.dumps(it, ensure_ascii=False)))
        n_doc += sum(len(v) for v in it["docs"].values())
        n_pay += len(it["payments"])
    conn.commit()
    return {"executors": len(items), "docs": n_doc, "payments": n_pay}


def onec_executor_request(conn) -> list[dict]:
    by: dict[str, dict] = {}
    for (data,) in conn.execute("SELECT data FROM uat_deals").fetchall():
        d = json.loads(data)
        inn = re.sub(r"\D", "", str(d.get("exec_inn") or ""))
        if len(inn) not in (10, 12):
            continue
        e = by.setdefault(inn, {"inn": inn, "numbers": [], "since": ""})
        st = (d.get("start") or d.get("end") or "")[:10]
        if st:
            try:
                early = (datetime.strptime(st, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
                e["since"] = min(e["since"], early) if e["since"] else early
            except ValueError:
                pass
        n = str(d.get("exec_doc") or "").strip()
        if n and "-" in n and any(ch.isdigit() for ch in n) and n not in e["numbers"]:
            e["numbers"].append(n)
    for e in by.values():
        e["since"] = e["since"] or "2026-09-01"
    return list(by.values())


def onec_executor_for_deal(conn, d: dict) -> dict | None:
    """Документ исполнителя и оплаты ему по данным 1С. Документ — по номеру из Excel и ИНН исполнителя; оплаты — списания исполнителю
    от даты начала работ: те, где в назначении есть номер документа/счёта, помечены как «по документу», остальные — как «возможные»."""
    inn = re.sub(r"\D", "", str(d.get("exec_inn") or ""))
    row = conn.execute("SELECT data FROM uat_1c WHERE kind='exec' AND key=?", (inn,)).fetchone() if inn else None
    if not row:
        return None
    it = json.loads(row["data"])
    no = str(d.get("exec_doc") or "").strip()
    ref_date = d.get("start") or d.get("end") or ""
    doc = None
    for cand in next((v for k, v in it["docs"].items() if _same_num(k, no)), []) if no else []:
        dd = _days(cand["date"], ref_date) if ref_date else None
        if cand.get("inn") == inn and (dd is None or -45 <= dd <= 120):
            doc = cand
            break
    want_sum = float(d.get("sum_i") or 0)
    pays = []
    for p in it["payments"]:
        if ref_date and (_days(p["date"], ref_date) or 0) < -5:
            continue
        by_doc = bool(no) and (no.lower() in p["purpose"].lower() or re.sub(r"\D", "", no)[-5:] in p["purpose"])
        pays.append({**p, "by_doc": by_doc, "same_sum": abs(float(p["amount"] or 0) - want_sum) < 1})
    pays = [p for p in pays if p["by_doc"] or p["same_sum"]][:6]
    paid = round(sum(p["amount"] for p in pays), 2)
    if want_sum:
        paid = min(paid, want_sum)   # у исполнителя бывает несколько одинаковых по сумме сделок: больше суммы сделки не засчитываем
    return {"inn": inn, "cp": it["cp"][0] if it["cp"] else "", "doc": doc, "doc_missing": bool(no) and doc is None, "payments": pays, "paid": paid}


def _payments(conn, deal_id: str) -> list[dict]:
    try:
        return [dict(r) for r in conn.execute("SELECT id, number, op_at, amount, doc1c, payer_name FROM pay_cache "
                                              "WHERE deal_id=? AND direction='income' AND status='executed' ORDER BY op_at", (deal_id,)).fetchall()]
    except sqlite3.Error:
        return []


def _invoices(conn, deal_id: str) -> list[dict]:
    try:
        return [dict(r) for r in conn.execute("SELECT number, issued, amount, balance, status FROM inv_cache WHERE deal_id=? ORDER BY issued", (deal_id,)).fetchall()]
    except sqlite3.Error:
        return []


def _onec_flags(onec: dict | None, sum_z: float, pay_state: str) -> list[dict]:
    """Расхождения между данными расчёта и 1С — для финотдела и аналитика."""
    if onec is None:
        return []
    if not onec.get("found"):
        return [{"level": "warn", "text": "реализация не подтверждена в 1С: " + (onec.get("note") or "документ не найден")}]
    out = []
    if not onec.get("posted"):
        out.append({"level": "crit", "text": f"реализация {onec['number']} в 1С не проведена"})
    if sum_z and abs(float(onec["amount"] or 0) - sum_z) > 1:
        out.append({"level": "warn", "text": f"сумма реализации в 1С {money(onec['amount'])} ≠ сумма заказчика в расчёте {money(sum_z)}"})
    paid, amt = onec.get("paid") or 0.0, float(onec.get("amount") or 0)
    if pay_state == "paid" and paid < amt - 1:
        out.append({"level": "warn", "text": f"в расчёте сделка оплачена, а поступлений в 1С по реализации {money(paid)} из {money(amt)}"})
    elif pay_state != "paid" and amt and paid >= amt - 1:
        out.append({"level": "info", "text": f"в 1С реализация оплачена полностью ({money(paid)}), в расчёте оплаты нет — проверьте перенос"})
    return out


def _exec_flags(ex: dict | None, d: dict) -> list[dict]:
    if ex is None:
        return []
    out = []
    no = str(d.get("exec_doc") or "").strip()
    if not no or no.lower() in NO_DOC:
        return out
    if ex["doc_missing"]:
        out.append({"level": "warn", "text": f"документ исполнителя {no} не найден в 1С по ИНН {ex['inn']}"})
    elif ex["doc"]:
        doc = ex["doc"]
        if not doc["posted"]:
            out.append({"level": "crit", "text": f"документ исполнителя {doc['number']} в 1С не проведён"})
        if d.get("sum_i") and abs(float(doc["amount"] or 0) - float(d["sum_i"])) > 1:
            out.append({"level": "warn", "text": f"сумма документа исполнителя в 1С {money(doc['amount'])} ≠ расчёт {money(d['sum_i'])}"})
        if not ex["paid"]:
            out.append({"level": "info", "text": f"документ исполнителя {doc['number']} проведён, оплат исполнителю в выгрузке 1С нет"})
    return out


def deal_fingerprint(d: dict, c: dict) -> str:
    """Что видел финансист при проверке: деньги, стороны, даты и итог расчёта. Изменилось что-то из этого — отметка «Проверено» устарела."""
    keys = ("sum_z", "sum_i", "form_z", "form_i", "org_z", "org_i", "inn_z", "exec_inn", "start", "end")
    return json.dumps([d.get(k) for k in keys] + [c.get("delta"), c.get("total_zp")], ensure_ascii=False, default=str)


def ledger_row(conn, d: dict) -> dict:
    shares = _shares(conn, d["id"])
    c = calc_deal(conn, d, shares)
    pays = _payments(conn, d["id"])
    paid = round(sum(p["amount"] for p in pays), 2)
    if d.get("paid_sum"):
        paid = max(paid, float(d["paid_sum"]))
    xl = d.get("excel") or {}
    sum_z = d.get("sum_z") or 0.0
    if xl:
        pay_state = "paid" if str(xl.get("pay") or "").lower().startswith("оплач") else "none"
    else:
        pay_state = "paid" if sum_z and paid >= sum_z - 1 else ("partial" if paid > 0 else "none")
    reasons = []
    if pay_state != "paid":
        reasons.append("нет оплаты от заказчика" if pay_state == "none" else "оплата неполная")
    if xl:
        if str(d.get("exec_doc") or "").strip().lower() in NO_DOC:
            reasons.append("нет документа от исполнителя")
    if not d.get("realiz_no") or str(d.get("realiz_no")).strip().lower() in NO_DOC:
        reasons.append("нет реализации")
    onec = onec_for_deal(conn, d)
    if onec and onec.get("found") and onec.get("auto") and onec.get("posted") and "нет реализации" in reasons:
        reasons.remove("нет реализации")        # номера в сделке нет, но реализация найдена по ИНН и сумме
    flags = _onec_flags(onec, sum_z, pay_state)
    if onec and onec.get("found") and onec.get("auto"):
        flags.append({"level": "info", "text": f"реализация {onec['number']} от {onec['date']} найдена автоматически по ИНН, сумме и датам: внесите номер в сделку CRM"})
    ex1c = onec_executor_for_deal(conn, d)
    flags += _exec_flags(ex1c, d)
    if not xl and sum_z and paid > sum_z + 1:
        flags.append({"level": "warn", "text": f"переплата заказчика: оплачено {money(paid)} при сумме сделки {money(sum_z)} — излишек {money(paid - sum_z)}, проверьте перенос на следующую сделку"})
    rev = conn.execute("SELECT * FROM uat_review WHERE deal_id=?", (d["id"],)).fetchone()
    review_stale = bool(rev and rev["status"] == "ok" and rev["fp"] and rev["fp"] != deal_fingerprint(d, c))
    if review_stale:
        flags.append({"level": "warn", "text": f"после проверки ({rev['who']}, {rev['ts']}) данные сделки изменились — деньги, стороны или даты. Проверьте заново."})
    if d.get("people") is not None and not xl:
        have = {x["manager_id"] for x in shares}
        want = set(d["people"])
        if have != want:
            def nm(ids):
                return ", ".join(sorted((conn.execute("SELECT name FROM uat_people WHERE id=?", (i,)).fetchone() or [f"пользователь {i}"])[0] for i in ids)) or "—"
            flags.append({"level": "warn", "text": f"состав менеджеров в CRM ({nm(want)}) не совпадает с долями здесь ({nm(have)}) — проверьте доли"})
    inc, exp = c.get("income") or {}, c.get("expense") or {}
    month = d.get("month") or (d.get("end") or "")[:7] or (d.get("start") or "")[:7] or d.get("_loaded_month") or ""
    if c["errors"]:
        status = "blocked"
    elif reasons:
        status = "carry"
    elif rev and rev["status"] == "ok" and not review_stale:
        status = "payable"
    else:
        status = "review"
    deal_no = str(d.get("deal_no") or "").strip() or ("" if xl else str(d.get("number") or ""))
    return {"id": d["id"], "number": d.get("number"), "deal_no": deal_no, "month": month, "date": c["date"], "start": d.get("start"), "end": d.get("end"),
            "customer": d.get("customer"), "inn_z": d.get("inn_z"), "org_z": d.get("org_z"), "form_z": d.get("form_z"),
            "exec_name": d.get("exec_name"), "exec_inn": d.get("exec_inn"), "org_i": d.get("org_i"), "form_i": d.get("form_i"),
            "sum_z": inc.get("total", sum_z), "vat_z": inc.get("vat"), "np_z": inc.get("np"), "rate_np_z": inc.get("rate"),
            "sum_i": exp.get("total", d.get("sum_i")), "vat_i": exp.get("vat"), "np_i": exp.get("np"), "rate_np_i": exp.get("rate"),
            "delta": c["delta"], "participants": c["participants"], "total_zp": c.get("total_zp"), "errors": c["errors"],
            "realiz_no": d.get("realiz_no") or "", "realiz_date": d.get("realiz_date") or "", "exec_doc": d.get("exec_doc") or "",
            "payments": pays, "paid": paid, "pay_state": pay_state, "invoices": _invoices(conn, d["id"]),
            "onec": onec, "exec1c": ex1c, "onec_flags": flags, "reasons": reasons, "status": status, "excel": xl or None, "equipment": xl.get("equipment") if xl else "", "note": xl.get("note") if xl else "",
            "review": dict(rev) if rev else None, "review_stale": review_stale, "source": "excel" if xl else "crm",
            "stage": str(d.get("stage") or ""), "stage_name": STAGE_NAMES.get(str(d.get("stage") or ""), "")}


# ------------------------------------------------ автопривязка документов исполнителей (этап 1)
AMOUNT_TOL = 1.5        # допуск по сумме, руб.: в Excel и 1С копейки округлены по-разному (28999,98 / 29000)
DATE_BEFORE, DATE_AFTER = 10, 45   # окно даты документа относительно начала работ, дней
_ORG1C = (("ск техноресурс", "СК Техноресурс"), ("автолайн", "Автолайн"), ("бастион", "Бастион"), ("техноресурс", "Техноресурс"))


def _org_from_1c(name: str) -> str:
    n = (name or "").lower()
    return next((v for k, v in _ORG1C if k in n), name or "")


def _pair_score(deal: dict, doc: dict) -> tuple[float, dict]:
    """Оценка пары «сделка — документ исполнителя». Сумма — главный признак, дата и организация уточняют."""
    sc, why = 0.0, {}
    diff = abs(float(doc["amount"] or 0) - float(deal.get("sum_i") or 0))
    why["amount_diff"] = round(diff, 2)
    if diff <= AMOUNT_TOL:
        sc += 50
    ref = deal.get("start") or deal.get("end") or ""
    dd = _days(doc["date"], ref) if ref else None
    why["days"] = dd
    if dd is not None and -DATE_BEFORE <= dd <= DATE_AFTER:
        sc += 20 - min(abs(dd), 45) / 3.0
    if deal.get("org_i") and _org_from_1c(doc.get("org")) == deal["org_i"]:
        sc += 10
        why["org"] = True
    return sc, why


def auto_link_executor_docs(conn, rows: list[dict]) -> dict:
    """Привязывает документы «Поступление» из 1С к сделкам по ИНН исполнителя, сумме, дате и организации — без номера документа.
    Один документ — одной сделке (жадно по убыванию оценки). Возвращает исключения для очереди финотдела."""
    by_inn: dict[str, list[dict]] = {}
    for r in rows:
        inn = re.sub(r"\D", "", str(r.get("exec_inn") or ""))
        if len(inn) in (10, 12) and (r.get("sum_i") or 0) > 0:
            by_inn.setdefault(inn, []).append(r)
    exceptions: list[dict] = []
    for inn, deals in by_inn.items():
        row = conn.execute("SELECT data FROM uat_1c WHERE kind='exec' AND key=?", (inn,)).fetchone()
        if not row:
            continue
        rec = json.loads(row["data"])
        docs = [x for x in rec.get("postings", []) if x.get("amount")]
        cp1c = rec["cp"][0] if rec.get("cp") else ""
        for dl in deals:     # ИНН исполнителя в сделке не соответствует названию — типичная ошибка при заполнении
            a_, b_ = _norm_name(dl.get("exec_name") or ""), _norm_name(cp1c)
            if a_ and b_ and not (a_ & b_):
                exceptions.append({"type": "name_inn_mismatch", "deal": dl["id"], "text": f"в сделке исполнитель «{dl.get('exec_name')}», а ИНН {inn} в 1С принадлежит «{cp1c}» — перепутан исполнитель или ИНН"})
        pairs = []
        for dl in deals:
            for dc in docs:
                sc, why = _pair_score(dl, dc)
                if sc >= 55:              # сумма совпала и дата рядом, либо сумма + организация
                    pairs.append((sc, dl["id"], dc["number"] + "|" + dc["date"], why))
        pairs.sort(key=lambda t: -t[0])
        taken_d, taken_c, link = set(), set(), {}
        for sc, did, ck, why in pairs:
            if did in taken_d or ck in taken_c:
                continue
            taken_d.add(did); taken_c.add(ck); link[did] = (sc, ck, why)
        dmap = {dc["number"] + "|" + dc["date"]: dc for dc in docs}
        for dl in deals:
            alt = [p for p in pairs if p[1] == dl["id"]]
            if dl["id"] in link:
                sc, ck, why = link[dl["id"]]
                second = max([p[0] for p in alt if p[2] != ck] or [0])
                conf = "high" if sc - second >= 3 or second == 0 else "weak"
                dl["exec_auto"] = {"status": "linked", "confidence": conf, "score": round(sc, 1), "doc": dmap[ck], "why": why, "alternatives": len(alt) - 1}
                if not dmap[ck]["posted"]:
                    exceptions.append({"type": "not_posted", "deal": dl["id"], "text": f"документ {dmap[ck]['number']} исполнителя не проведён в 1С"})
                if conf == "weak":
                    exceptions.append({"type": "ambiguous", "deal": dl["id"], "text": f"сделке подходит несколько документов исполнителя ({len(alt)}): выбран {dmap[ck]['number']} от {dmap[ck]['date']}, подтвердите"})
            else:
                dl["exec_auto"] = {"status": "none", "confidence": None, "doc": None, "alternatives": 0}
        for dl in deals:                 # та же сделка в файле второго менеджера: документ уже привязан к «близнецу»
            if dl["exec_auto"]["status"] != "none":
                continue
            twin = next((t for t in deals if t is not dl and t["exec_auto"]["status"] == "linked" and t.get("inn_z") == dl.get("inn_z")
                         and abs((t.get("sum_i") or 0) - (dl.get("sum_i") or 0)) < 0.05 and t.get("start") == dl.get("start")), None)
            if twin:
                dl["exec_auto"] = {**twin["exec_auto"], "status": "twin", "confidence": "twin"}
                continue
            near = [dc for dc in docs if dc["number"] + "|" + dc["date"] not in taken_c and dl.get("start")
                    and -DATE_BEFORE <= (_days(dc["date"], dl["start"]) or 999) <= DATE_AFTER]
            if near:
                best = min(near, key=lambda dc: abs(float(dc["amount"]) - float(dl["sum_i"])))
                dl["exec_auto"] = {"status": "amount_mismatch", "confidence": None, "doc": best, "alternatives": len(near)}
                exceptions.append({"type": "amount_mismatch", "deal": dl["id"], "text": f"у исполнителя есть документ {best['number']} от {best['date']} на {money(best['amount'])}, а в сделке {money(dl['sum_i'])} — ошибка суммы в CRM или в 1С?"})
            else:
                exceptions.append({"type": "no_doc", "deal": dl["id"], "text": "документа исполнителя в 1С не найдено"})
        for dc in docs:                  # документы за месяц сделок без сделки — возможно, ошибка менеджера или исполнителя в CRM
            ck = dc["number"] + "|" + dc["date"]
            ref_dates = [d.get("start") for d in deals if d.get("start")]
            if ck not in taken_c and ref_dates and any(-DATE_BEFORE <= (_days(dc["date"], rd) or 999) <= DATE_AFTER for rd in ref_dates):
                exceptions.append({"type": "orphan_doc", "deal": None, "inn": inn, "text": f"документ {dc['number']} от {dc['date']} на {money(dc['amount'])} ({deals[0].get('exec_name')}) нет среди загруженных сделок (возможно, сделка другого менеджера)", "info": True})
    return {"exceptions": exceptions}


_EXC_CACHE: dict = {}


def _apply_auto_docs(rows: list[dict]) -> None:
    """Автопривязка влияет на расчёт: уверенно найденный документ снимает причину переноса «нет документа от исполнителя»;
    расхождение с номером из Excel — замечание. Слабая привязка и «близнец» статус не меняют."""
    for r in rows:
        a = r.get("exec_auto")
        if not a or not a.get("doc"):
            continue
        doc, xd = a["doc"], str(r.get("exec_doc") or "").strip()
        if xd and xd.lower() not in NO_DOC and not _same_num(xd, doc["number"]) and a["status"] == "linked":
            r["onec_flags"].append({"level": "warn", "text": f"в Excel указан документ исполнителя {xd}, а по данным 1С подходит {doc['number']} от {doc['date']}"})
        if a["status"] in ("linked", "twin") and a["confidence"] in ("high", "twin") and doc["posted"] and "нет документа от исполнителя" in r["reasons"]:
            r["reasons"].remove("нет документа от исполнителя")
            r["onec_flags"].append({"level": "info", "text": f"документ исполнителя найден автоматически: {doc['number']} от {doc['date']} на {money(doc['amount'])}"})
            rv = r.get("review")
            r["status"] = "blocked" if r["errors"] else "carry" if r["reasons"] else "payable" if rv and rv["status"] == "ok" else "review"


def _group_sum_check(rows: list[dict]) -> None:
    """Одна реализация 1С может закрывать несколько сделок: сумму сверяем с суммой сделок, делящих реализацию."""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        o = r.get("onec")
        if o and o.get("found"):
            groups.setdefault(o["number"] + o["date"], []).append(r)
    used: dict[str, set] = {}                       # платёж по предоплате могут «присвоить» сразу две реализации на одну сумму
    for key, g in groups.items():
        for rc in g[0]["onec"].get("receipts") or []:
            if str(rc.get("by") or "").startswith("предоплата"):
                used.setdefault(rc["number"], set()).add(key)
    for key, g in groups.items():
        for rc in g[0]["onec"].get("receipts") or []:
            if len(used.get(rc["number"], ())) > 1:
                for r in g:
                    r["onec_flags"].append({"level": "warn", "text": f"платёж {rc['number']} подходит сразу нескольким реализациям по сумме — проверьте, к какой он относится"})
    for g in groups.values():
        if len(g) < 2:
            continue
        o, total = g[0]["onec"], round(sum(x["sum_z"] or 0 for x in g), 2)
        for r in g:
            r["onec_flags"] = [f for f in r["onec_flags"] if not f["text"].startswith("сумма реализации")]
            r["onec"]["shared_with"] = len(g) - 1
        if abs(float(o["amount"] or 0) - total) > 1:
            for r in g:
                r["onec_flags"].append({"level": "warn", "text": f"реализация {o['number']} {money(o['amount'])} ≠ сумма {len(g)} сделок по ней {money(total)}"})


# ------------------------------------------------ проверка помощников (15.12.2026)
# По каждой сделке CRM помощник подтверждает три вещи; система сама ищет в 1С и ставит подсказку, но решает человек.
# Без трёх «да» сделка не к выплате (решение владельца): переносится, пока помощник не подтвердит.
STAGE_NAMES = {"173": "Период закрыт", "6523": "Работа завершена"}
CHECKS = {"closing": "Закрывающие документы заказчику выставлены",
          "paid": "Оплата от заказчика поступила в полном объёме",
          "exec": "Входящие документы от исполнителя получены"}
CHECK_SHORT = {"closing": "закрывающие заказчику", "paid": "оплата", "exec": "документы исполнителя"}


def _auto_checks(r: dict) -> dict:
    """Подсказки системы по трём пунктам: ok — в 1С/CRM нашлось, no — явно нет, unknown — не смогла определить, na — не требуется."""
    out = {}
    o = r.get("onec")
    sum_z = float(r.get("sum_z") or 0)
    if o and o.get("found"):
        txt = f"реализация №{o['number']} от {o['date']} на {money(o['amount'])}"
        if not o.get("posted"):
            out["closing"] = ("no", txt + " — в 1С не проведена")
        elif sum_z and abs(float(o["amount"] or 0) - sum_z) > 1 and not o.get("shared_with"):
            out["closing"] = ("unknown", txt + f", а сумма сделки {money(sum_z)}")
        else:
            out["closing"] = ("ok", txt)
    elif r.get("realiz_no") and str(r["realiz_no"]).strip().lower() not in NO_DOC:
        out["closing"] = ("unknown", f"в сделке указана реализация {r['realiz_no']}, но в выгрузке 1С её нет" + (f" ({o['note']})" if o and o.get("note") else ""))
    else:
        out["closing"] = ("no", "в сделке нет номера реализации, в 1С не найдена")
    paid = float(r.get("paid") or 0)
    if o and o.get("found") and o.get("amount"):
        paid = max(paid, float(o.get("paid") or 0))
        need = float(o["amount"])
    else:
        need = sum_z
    if need and paid >= need - 1:
        out["paid"] = ("ok", f"оплачено {money(paid)} из {money(need)}")
    elif paid > 0:
        out["paid"] = ("no", f"оплачено {money(paid)} из {money(need)} — не хватает {money(need - paid)}")
    else:
        out["paid"] = ("no", "оплат от заказчика нет")
    a, inn = r.get("exec_auto"), str(r.get("exec_inn") or "").strip()
    doc = (a or {}).get("doc")
    xd = str(r.get("exec_doc") or "").strip()
    if not inn or inn == "-":
        out["exec"] = ("na", "исполнитель не указан (своя техника или без исполнителя) — подтвердите, что документы не нужны")
    elif doc and doc.get("posted") and a.get("status") in ("linked", "twin"):
        out["exec"] = ("ok", f"документ №{doc['number']} от {doc['date']} на {money(doc['amount'])} ({r.get('exec_name') or inn})")
    elif xd and xd.lower() not in NO_DOC:
        out["exec"] = ("unknown", f"в сделке указан документ {xd}, в 1С не подтверждён")
    else:
        out["exec"] = ("no", f"документа от исполнителя {r.get('exec_name') or inn} в 1С не найдено")
    return out


def _apply_checks(conn, rows: list[dict]) -> None:
    """Подтверждения помощников и их влияние на статус сделки (только для сделок из CRM: строки Excel — архив)."""
    man: dict[str, dict] = {}
    for x in conn.execute("SELECT * FROM uat_checks").fetchall():
        man.setdefault(x["deal_id"], {})[x["kind"]] = dict(x)
    for r in rows:
        if r.get("source") != "crm":
            continue
        auto = _auto_checks(r)
        mine = man.get(r["id"], {})
        r["checks"] = {k: {"label": CHECKS[k], "auto": auto[k][0], "auto_text": auto[k][1], "manual": mine.get(k)} for k in CHECKS}
        no = [CHECK_SHORT[k] for k in CHECKS if (mine.get(k) or {}).get("status") == "no"]
        miss = [CHECK_SHORT[k] for k in CHECKS if k not in mine]
        for k in CHECKS:
            m = mine.get(k)
            if m and m["status"] == "yes" and m.get("auto") and m["auto"] != auto[k][0] and auto[k][0] == "no":
                r["onec_flags"].append({"level": "warn", "text": f"«{CHECK_SHORT[k]}»: помощник подтвердил ({m['who']}, {m['ts']}), но теперь данные говорят обратное — {auto[k][1]}. Перепроверьте"})
        r["checks_done"] = not no and not miss
        if no:
            r["reasons"].append("помощник: нет — " + ", ".join(no))
        if miss:
            r["reasons"].append("не подтверждено помощником: " + ", ".join(miss))
        if (no or miss) and r["status"] != "blocked":
            r["status"] = "carry"


@router.post("/uat-test/api/check")
async def api_check(request: Request):
    """Отметка помощника по сделке: kind — closing/paid/exec, status — yes/no/clear. «Нет» — только с комментарием."""
    body = await request.json()
    conn = _db(request.app.state.settings)
    did, kind, st = str(body.get("deal_id") or ""), str(body.get("kind") or ""), str(body.get("status") or "")
    who = str(body.get("who") or "").strip()
    if not who or who == "не указано":
        return JSONResponse({"ok": False, "error": "укажите своё имя вверху страницы — без него отметка не ставится"}, status_code=400)
    if kind not in CHECKS or st not in ("yes", "no", "clear"):
        return JSONResponse({"ok": False, "error": "неизвестный пункт или статус"}, status_code=400)
    if not conn.execute("SELECT 1 FROM uat_deals WHERE deal_id=?", (did,)).fetchone():
        return JSONResponse({"ok": False, "error": "сделки нет в тесте"}, status_code=404)
    comment = str(body.get("comment") or "").strip()[:300]
    if st == "no" and not comment:
        return JSONResponse({"ok": False, "error": "для «нет» напишите, чего не хватает"}, status_code=400)
    old = conn.execute("SELECT status, who, comment FROM uat_checks WHERE deal_id=? AND kind=?", (did, kind)).fetchone()
    if st == "clear":
        conn.execute("DELETE FROM uat_checks WHERE deal_id=? AND kind=?", (did, kind))
    else:
        row = conn.execute("SELECT data FROM uat_deals WHERE deal_id=?", (did,)).fetchone()
        auto = ""
        try:
            d = json.loads(row["data"])
            rr = ledger_row(conn, d)
            auto = _auto_checks(rr)[kind][0]
        except Exception:  # noqa: BLE001 — подсказка не обязательна для сохранения отметки
            logger.exception("подсказка проверки сделки %s", did)
        conn.execute("INSERT OR REPLACE INTO uat_checks (deal_id, kind, status, who, ts, comment, auto) VALUES (?,?,?,?,?,?,?)",
                     (did, kind, st, who, datetime.now().strftime("%Y-%m-%d %H:%M"), comment, auto))
    _log(conn, who, f"проверка помощника «{CHECK_SHORT[kind]}», сделка {did}", dict(old) if old else None, st, comment)
    conn.commit()
    return {"ok": True}


def month_rows(conn, month: str) -> list[dict]:
    out = []
    for r in conn.execute("SELECT data, loaded_at FROM uat_deals").fetchall():
        d = json.loads(r["data"])
        d["_loaded_month"] = (r["loaded_at"] or "")[:7]
        row = ledger_row(conn, d)
        if row["month"] == month:
            out.append(row)
    _group_sum_check(out)
    res = auto_link_executor_docs(conn, out)
    _apply_auto_docs(out)
    _apply_checks(conn, out)
    _EXC_CACHE[month] = res["exceptions"]
    return sorted(out, key=lambda x: (x["date"] or "", str(x["number"])))


def months(conn) -> list[str]:
    ms = set()
    for r in conn.execute("SELECT data, loaded_at FROM uat_deals").fetchall():
        d = json.loads(r["data"])
        ms.add(d.get("month") or (d.get("end") or "")[:7] or (d.get("start") or "")[:7] or (r["loaded_at"] or "")[:7])
    return sorted((m for m in ms if m), reverse=True)


def payroll(conn, month: str, rows: list[dict]) -> list[dict]:
    """Ведомость по менеджерам за месяц: начисление по сделкам + корректировки из свода Excel (оклад, ДЗ, выдано)."""
    by: dict[str, dict] = {}
    for rw in rows:
        for p in rw["participants"]:
            if p["manager_id"] == "xl-other":
                continue
            m = by.setdefault(p["manager_id"], {"manager_id": p["manager_id"], "name": p["name"], "deals": 0, "delta": 0.0, "accrued": 0.0,
                                                 "payable": 0.0, "review": 0.0, "carry": 0.0, "blocked": 0})
            m["deals"] += 1
            m["delta"] += p["delta"] or 0.0
            z = p["zp"] or 0.0
            if rw["status"] == "blocked":
                m["blocked"] += 1
                continue
            m["accrued"] += z
            m[{"payable": "payable", "review": "review", "carry": "carry"}[rw["status"]]] += z
    sv = {}
    for r in conn.execute("SELECT v FROM uat_meta WHERE k LIKE 'svod:%'").fetchall():
        x = json.loads(r["v"])
        if x.get("_month") == month:
            sv[x["_manager_id"]] = x
    for mid, x in sv.items():
        by.setdefault(mid, {"manager_id": mid, "name": x["_manager_name"], "deals": 0, "delta": 0.0, "accrued": 0.0, "payable": 0.0, "review": 0.0, "carry": 0.0, "blocked": 0})
    out = []
    for mid, m in by.items():
        x = sv.get(mid)
        so = conn.execute("SELECT * FROM uat_signoff WHERE month=? AND manager_id=?", (month, mid)).fetchone()
        m = {k: (r2(v) if isinstance(v, float) else v) for k, v in m.items()}
        m["extras"] = None
        if x:
            ex = {k: float(x.get(k) or 0) for k in ("Оклад", "Премия", "Прочие начисления", "Корректировка на ДЗ", "Штрафы", "Выдано")}
            ex["Корректировка на ДЗ"] = float(x.get("Корректировка на ДЗ") or 0)
            base = m["accrued"] + ex["Оклад"] + ex["Премия"] + ex["Прочие начисления"] - ex["Корректировка на ДЗ"] - ex["Штрафы"]
            ex["К выдаче по начисленному"] = r2(base)
            ex["К выдаче по проверенному"] = r2(m["payable"] + ex["Оклад"] + ex["Премия"] + ex["Прочие начисления"] - ex["Корректировка на ДЗ"] - ex["Штрафы"])
            ex["Excel: итого к выдаче"] = float(x.get("Итого к выдаче ЗП") or 0)
            ex["Excel: остаток к выдаче"] = float(x.get("Остаток к выдаче") or 0)
            m["extras"] = ex
        m["signoff"] = dict(so) if so else None
        if so and so["accrued"] is not None:
            m["signoff"]["stale"] = abs(m["accrued"] - so["accrued"]) > 0.005 or abs(m["payable"] - (so["payable"] or 0.0)) > 0.005
        out.append(m)
    return sorted(out, key=lambda z: z["name"])


def _group(rows: list[dict], key: str) -> list[dict]:
    g: dict[str, dict] = {}
    for r in rows:
        if r["delta"] is None:
            continue
        k = (r.get(key) or "—").strip() or "—"
        x = g.setdefault(k, {"name": k, "deals": 0, "revenue": 0.0, "delta": 0.0, "zp": 0.0})
        x["deals"] += 1
        x["revenue"] += r["sum_z"] or 0
        x["delta"] += r["delta"]
        x["zp"] += r["total_zp"] or 0
    res = sorted(g.values(), key=lambda z: -z["delta"])
    for x in res:
        x["margin"] = round(x["delta"] / x["revenue"] * 100, 1) if x["revenue"] else None
        x["revenue"], x["delta"], x["zp"] = r2(x["revenue"]), r2(x["delta"]), r2(x["zp"])
    return res


def analysis(rows: list[dict]) -> dict:
    """Оценка экономиста: итоги, срезы и замечания. Пороги — допущения (константы вверху раздела), а не правила компании."""
    ok = [r for r in rows if r["delta"] is not None]
    rev = sum(r["sum_z"] or 0 for r in ok)
    exp = sum(r["sum_i"] or 0 for r in ok)
    delta = sum(r["delta"] for r in ok)
    zp = sum(r["total_zp"] or 0 for r in ok)
    tax = sum((r["vat_z"] or 0) + (r["np_z"] or 0) + (r["vat_i"] or 0) + (r["np_i"] or 0) for r in ok)
    f: list[dict] = []

    def add(level, text, deal=None):
        f.append({"level": level, "text": text, "deal": deal})
    for r in rows:
        tag = f"№{r['number']} {r['customer'] or ''}".strip()
        for fl in r.get("onec_flags") or []:
            add(fl["level"], f"{tag}: {fl['text']}", r["id"])
        if r["errors"]:
            add("crit", f"{tag}: расчёт заблокирован — {r['errors'][0]}", r["id"])
            continue
        if r["delta"] < 0:
            add("crit", f"{tag}: отрицательная дельта {money(r['delta'])}", r["id"])
        elif r["sum_z"] and r["delta"] / r["sum_z"] * 100 < LOW_MARGIN_PCT:
            add("warn", f"{tag}: тонкая сделка — дельта {money(r['delta'])} это {r['delta'] / r['sum_z'] * 100:.1f}% выручки (порог {LOW_MARGIN_PCT:.0f}%)", r["id"])
        for reason in r["reasons"]:
            add("warn", f"{tag}: {reason} — сделка уходит в перенос", r["id"])
        for p in r["participants"]:
            if p["rate"] is not None and p["rate"] > HIGH_RATE_PCT and p["share"]:
                add("info", f"{tag}: ставка {p['name']} {p['rate']:g}% выше {HIGH_RATE_PCT:g}%", r["id"])
        if r["form_z"] == "Нал" and (r["sum_z"] or 0) > 0:
            add("info", f"{tag}: наличные от заказчика {money(r['sum_z'])} — налоги не начислены (допущение теста)", r["id"])
    by_c, by_e = _group(ok, "customer"), _group(ok, "exec_name")
    for nm, g in (("заказчик", by_c), ("исполнитель", by_e)):
        if g and delta > 0 and g[0]["delta"] / delta * 100 > CONCENTRATION_PCT:
            add("info", f"Концентрация: {nm} «{g[0]['name']}» даёт {g[0]['delta'] / delta * 100:.0f}% дельты месяца")
    summary = []
    if ok:
        summary.append(f"За месяц {len(ok)} сделок на сумму {money(rev)} ₽ у заказчиков и {money(exp)} ₽ у исполнителей. Налоги {money(tax)} ₽, дельта без налогов {money(delta)} ₽ — {delta / rev * 100:.1f}% выручки." if rev else "Выручки нет.")
        if delta > 0:
            summary.append(f"Начислено ЗП менеджерам {money(zp)} ₽ — {zp / delta * 100:.1f}% дельты; компании остаётся {money(delta - zp)} ₽ до расходов.")
        carry = sum(1 for r in rows if r["status"] == "carry")
        if carry:
            summary.append(f"{carry} сделок не готовы к выплате: нет оплаты, реализации или документа исполнителя — они переносятся.")
        crit = sum(1 for x in f if x["level"] == "crit")
        summary.append("Критических замечаний нет." if not crit else f"Критических замечаний: {crit} — требуют решения до утверждения ведомости.")
    return {"totals": {"deals": len(ok), "revenue": r2(rev), "expense": r2(exp), "tax": r2(tax), "delta": r2(delta), "zp": r2(zp),
                       "margin": round(delta / rev * 100, 1) if rev else None, "zp_share": round(zp / delta * 100, 1) if delta > 0 else None},
            "findings": f, "by_customer": by_c, "by_executor": by_e, "by_org": _group(ok, "org_z"), "by_form": _group(ok, "form_z"), "summary": summary}


def money(x) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",") if x is not None else "—"


@router.get("/uat-test/api/ledger")
def api_ledger(request: Request, month: str = ""):
    conn = _db(request.app.state.settings)
    ms = months(conn)
    month = month or (ms[0] if ms else "")
    rows = month_rows(conn, month) if month else []
    return {"months": ms, "month": month, "rows": rows, "payroll": payroll(conn, month, rows), "analysis": analysis(rows)}


@router.post("/uat-test/api/review")
async def api_review(request: Request):
    """Отметка финансового отдела по сделке: проверено / вопрос / снять отметку."""
    body = await request.json()
    conn = _db(request.app.state.settings)
    did, st = str(body.get("deal_id") or ""), str(body.get("status") or "")
    who = str(body.get("who") or "").strip()
    if not who:
        return JSONResponse({"ok": False, "error": "укажите своё имя вверху страницы — без него отметка не ставится"}, status_code=400)
    if st not in ("ok", "question", "clear"):
        return JSONResponse({"ok": False, "error": "неизвестный статус"}, status_code=400)
    old = conn.execute("SELECT status, who, comment FROM uat_review WHERE deal_id=?", (did,)).fetchone()
    if st == "question" and not str(body.get("comment") or "").strip():
        return JSONResponse({"ok": False, "error": "для «вопрос» напишите комментарий"}, status_code=400)
    if st == "clear":
        conn.execute("DELETE FROM uat_review WHERE deal_id=?", (did,))
    else:
        fp = None
        drow = conn.execute("SELECT data FROM uat_deals WHERE deal_id=?", (did,)).fetchone()
        if drow:
            dd = json.loads(drow["data"])
            fp = deal_fingerprint(dd, calc_deal(conn, dd, _shares(conn, did)))
        conn.execute("INSERT OR REPLACE INTO uat_review (deal_id, status, who, ts, comment, fp) VALUES (?,?,?,?,?,?)",
                     (did, st, who, datetime.now().strftime("%Y-%m-%d %H:%M"), str(body.get("comment") or "")[:300], fp))
    _log(conn, who, f"проверка финотдела, сделка {did}", dict(old) if old else None, st, str(body.get("comment") or ""))
    conn.commit()
    return {"ok": True}


@router.get("/uat-test/api/exec-docs")
async def api_exec_docs(request: Request, month: str = ""):
    """Документы исполнителей по сделкам месяца: что привязалось само и очередь исключений для финотдела."""
    conn = _db(request.app.state.settings)
    month = month or (months(conn) or [""])[0]
    rows = month_rows(conn, month)
    items = [{"id": r["id"], "deal_no": r["deal_no"], "number": r["number"], "customer": r["customer"], "exec_name": r["exec_name"], "exec_inn": r["exec_inn"],
              "sum_i": r["sum_i"], "start": r["start"], "exec_doc": r["exec_doc"], "auto": r.get("exec_auto"), "status": r["status"]} for r in rows if r.get("exec_inn") and r["exec_inn"] != "-"]
    ex = _EXC_CACHE.get(month, [])
    names = {r["id"]: f"№{r['deal_no'] or r['number']} {r['customer'] or ''}".strip() for r in rows}
    for e in ex:
        e["deal_name"] = names.get(e.get("deal") or "", "")
    cnt = {k: sum(1 for i in items if (i["auto"] or {}).get("status") == k) for k in ("linked", "twin", "amount_mismatch", "none")}
    cnt["weak"] = sum(1 for i in items if (i["auto"] or {}).get("confidence") == "weak")
    return {"month": month, "items": items, "exceptions": ex, "counts": cnt, "total": len(items)}


@router.post("/uat-test/api/deal-no")
async def api_deal_no(request: Request):
    """Номер сделки CRM для строки из Excel (пока тест; дальше номер приходит из CRM сам)."""
    body = await request.json()
    conn = _db(request.app.state.settings)
    did, no = str(body.get("deal_id") or ""), re.sub(r"\s+", "", str(body.get("deal_no") or ""))[:20]
    who = str(body.get("who") or "").strip()
    if not who:
        return JSONResponse({"ok": False, "error": "укажите своё имя вверху страницы"}, status_code=400)
    if no and not no.isdigit():
        return JSONResponse({"ok": False, "error": "номер сделки — только цифры"}, status_code=400)
    row = conn.execute("SELECT data FROM uat_deals WHERE deal_id=?", (did,)).fetchone()
    if not row:
        return JSONResponse({"ok": False, "error": "сделка не найдена"}, status_code=404)
    d = json.loads(row["data"])
    old = d.get("deal_no") or ""
    d["deal_no"] = no
    conn.execute("UPDATE uat_deals SET data=? WHERE deal_id=?", (json.dumps(d, ensure_ascii=False), did))
    _log(conn, who, f"номер сделки, строка {did}", old, no)
    conn.commit()
    return {"ok": True}


@router.post("/uat-test/api/signoff")
async def api_signoff(request: Request):
    """Финотдел подтверждает ведомость менеджера за месяц. Нельзя, пока есть непроверенные или заблокированные сделки."""
    body = await request.json()
    conn = _db(request.app.state.settings)
    month, mid, who = str(body.get("month") or ""), str(body.get("manager_id") or ""), str(body.get("who") or "").strip()
    if not who:
        return JSONResponse({"ok": False, "error": "укажите своё имя вверху страницы"}, status_code=400)
    if body.get("clear"):
        conn.execute("DELETE FROM uat_signoff WHERE month=? AND manager_id=?", (month, mid))
        _log(conn, who, f"снято подтверждение ведомости {month}", mid, None)
        conn.commit()
        return {"ok": True}
    bad = [r for r in month_rows(conn, month) if any(p["manager_id"] == mid for p in r["participants"]) and r["status"] in ("review", "blocked")]
    if bad:
        return JSONResponse({"ok": False, "error": f"есть непроверенные или заблокированные сделки: {len(bad)}. Сначала отметьте их в реестре."}, status_code=400)
    cur = next((m for m in payroll(conn, month, month_rows(conn, month)) if m["manager_id"] == mid), {"accrued": 0.0, "payable": 0.0})
    conn.execute("INSERT OR REPLACE INTO uat_signoff (month, manager_id, who, ts, comment, accrued, payable) VALUES (?,?,?,?,?,?,?)",
                 (month, mid, who, datetime.now().strftime("%Y-%m-%d %H:%M"), str(body.get("comment") or "")[:300], cur["accrued"], cur["payable"]))
    _log(conn, who, f"подтверждена ведомость {month}", mid, "ok", str(body.get("comment") or ""))
    conn.commit()
    return {"ok": True}


@router.get("/uat-test/api/export.xlsx")
def api_export(request: Request, month: str = ""):
    """Ведомость и реестр в Excel — для бухгалтерии."""
    import io

    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.styles import Font
    conn = _db(request.app.state.settings)
    month = month or (months(conn)[0] if months(conn) else "")
    rows = month_rows(conn, month)
    wb = Workbook()
    ws = wb.active
    ws.title = "Ведомость"
    ws.append([f"Ведомость сдельной оплаты менеджеров за {month} (тестовый расчёт, не утверждено без подписи финотдела)"])
    ws.append(["Менеджер", "Сделок", "Дельта", "Начислено ЗП", "К выплате (проверено)", "На проверке", "Перенос", "Оклад", "Премия", "Прочие", "Корректировка ДЗ", "Штрафы", "К выдаче по начисленному", "Подтверждено финотделом"])
    for m in payroll(conn, month, rows):
        ex = m["extras"] or {}
        so = m["signoff"]
        ws.append([m["name"], m["deals"], m["delta"], m["accrued"], m["payable"], m["review"], m["carry"], ex.get("Оклад"), ex.get("Премия"), ex.get("Прочие начисления"),
                   ex.get("Корректировка на ДЗ"), ex.get("Штрафы"), ex.get("К выдаче по начисленному"), f"{so['who']} {so['ts']}" if so else "нет"])
    ws2 = wb.create_sheet("Реестр сделок")
    ws2.append(["№ сделки", "Сделка (строка)", "Месяц", "Дата услуги", "Заказчик", "ИНН З", "Наша компания (З)", "Форма З", "Сумма З", "НДС З", "НП З", "Исполнитель", "ИНН И", "Наша компания (И)", "Форма И",
                "Сумма И", "НДС И", "НП И", "Дельта", "Менеджеры (доля, ставка, ЗП)", "ЗП всего", "Реализация", "Документ исполнителя", "Оплачено", "Статус", "Причины переноса", "Проверка финотдела"])
    for r in rows:
        who = "; ".join(f"{p['name']} ({p['share']:g}, {p['rate'] if p['rate'] is not None else '—'}%, {p['zp'] if p['zp'] is not None else '—'})" for p in r["participants"])
        rv = r["review"]
        ws2.append([r["deal_no"], r["number"], r["month"], r["date"], r["customer"], r["inn_z"], r["org_z"], r["form_z"], r["sum_z"], r["vat_z"], r["np_z"], r["exec_name"], r["exec_inn"], r["org_i"], r["form_i"],
                    r["sum_i"], r["vat_i"], r["np_i"], r["delta"], who, r["total_zp"], r["realiz_no"], r["exec_doc"], r["paid"],
                    {"payable": "к выплате", "review": "на проверке", "carry": "перенос", "blocked": "заблокирован"}[r["status"]], "; ".join(r["reasons"]),
                    f"{rv['status']} {rv['who']} {rv['ts']} {rv['comment'] or ''}" if rv else "не проверено"])
    for w in (ws, ws2):
        for c in w[2 if w is ws else 1]:
            c.font = Font(bold=True)
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="uat-test-{month}.xlsx"'})
