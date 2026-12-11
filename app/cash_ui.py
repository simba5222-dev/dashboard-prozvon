"""Наличные: привязка приходов из группы «ЗАЛОГИ 2.0» к сделкам (01.12.2026, решение владельца: «вот так мы должны расписывать приходы из группы»).

Признаки операции (как у финансиста): Оплата, Залог, Дельта (+ «Возврат залога» — только отметка, к сделке не привязывается).
  Оплата — создаётся обычный платёж по сделке (наличные, проведён);
  Залог  — платёж с меткой [ЗАЛОГ] в описании: в «Сумму платежей» сделки не входит, пока залог не зачтён («Зачесть залог в оплату» убирает метку);
  Дельта — привязывается к сделке (запись с меткой [ДЕЛЬТА], в оплату не входит) и в сделке добавляется «Приход по дельте» на сумму «Часы З × Ставка З»,
           которые читаются из CRM при привязке (не со страницы).
Метки учитывает единое правило `app/pay_rules.py` (пересчёт при разноске, таймер сверки, закрытие периода).

Запись в Synergy — по правилам проекта: `post_once` без слепого повтора, перед отправкой защита от двойного нажатия (замок-статус `binding`), при неопределённом ответе
платёж ищется по метке `[нал …]` в описании, а не создаётся второй. После привязки «Сумма платежей» сделки пересчитывается в фоне. Отмена удаляет только платежи, у которых
в описании наша метка. Выключатель: DASH_CASH_BIND_MODE=off (привязка отключается, список остаётся).
Откуда приходы: из таблицы `zalogi_cash` (её наполняет scripts/load_zalogi_cash.py — читает группу, ничего в неё не пишет), начиная с даты `cash_since`.
"""
from __future__ import annotations

import json
import logging
import re

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.payments_ui import _shadow
from app.payments_ui import (FIELD_DEAL_SUM, FIELD_PAID, FIELD_RATE, TEMPLATES, _cached, _client, _company_deals, _create_payment, _db, _deal_view, _delete, _now, _num, _one,
                             _queue_tail, promote_new_deals, _run, _sel, _UserError, deal_payments)

logger = logging.getLogger(__name__)
router = APIRouter()
KINDS = ("Оплата", "Залог", "Дельта", "Возврат залога")
BINDABLE = ("Оплата", "Залог", "Дельта")
UNDEFINED = "Не определён"
FIELD_HOURS_Z = "custom-11379"      # «Часы З»
FIELD_FORM_Z, FIELD_ORG_Z = "custom-11914", "custom-84"      # «Форма оплаты З» и «Юр лицо З» (списки)


def is_cash_deal(form: str | None, org: str | None) -> bool:
    """Наличная сделка (решение владельца 01.12.2026): менеджер указал форму оплаты «НАЛ» и юр. лицо «ИП» (регистр и пробелы в CRM не важны: там «Нал», «ИП »)."""
    return (form or "").strip().upper() == "НАЛ" and (org or "").strip().upper() == "ИП"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cash_ops (
  id INTEGER PRIMARY KEY AUTOINCREMENT, src TEXT NOT NULL DEFAULT 'group', msg_id INTEGER, received_at TEXT, amount REAL, op_type TEXT, manager TEXT,
  purpose TEXT, customer TEXT, executor TEXT, status TEXT NOT NULL DEFAULT 'new',   -- new | binding | bound | partial | skipped
  hours REAL, asked_at TEXT, deal_id TEXT, deal_number TEXT, deal_name TEXT, deal_client TEXT, bound_at TEXT, bound_by TEXT, sim TEXT, note TEXT, pay_ids TEXT,
  UNIQUE (src, msg_id)
);
"""


def _ensure(conn) -> None:
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE cash_ops ADD COLUMN pay_ids TEXT")
    except Exception:   # noqa: BLE001 — колонка уже есть
        pass
    conn.execute("DELETE FROM cash_ops WHERE src = 'test'")   # остатки пробного стенда (до 01.12.2026): настоящих тестовых приходов в журнале быть не должно
    conn.commit()


def _mode(settings) -> str:
    return getattr(settings, "cash_bind_mode", "live")


def _since(settings) -> str:
    return getattr(settings, "cash_since", "2026-11-16")


def _kind_of(op_type: str | None) -> str:
    return op_type if op_type in KINDS else UNDEFINED


def sync_group(conn, since: str) -> int:
    """Приходы из группы (таблица zalogi_cash) → журнал привязки. Новые добавляются; у ещё не привязанных «Не определён» подтягивается пояснение менеджера, если он ответил позже."""
    try:
        src = conn.execute("SELECT msg_id, received_at, amount, manager, purpose, op_type, customer, executor FROM zalogi_cash WHERE substr(received_at,1,10) >= ?", (since,)).fetchall()
    except Exception:   # noqa: BLE001 — загрузчик ещё не запускали
        return 0
    n = 0
    for r in src:
        kind = _kind_of(r[5])
        n += conn.execute("INSERT OR IGNORE INTO cash_ops (src, msg_id, received_at, amount, op_type, manager, purpose, customer, executor) VALUES ('group',?,?,?,?,?,?,?,?)",
                          (r[0], r[1], r[2], kind, r[3], r[4], r[6], r[7])).rowcount
        if kind != UNDEFINED:
            conn.execute("UPDATE cash_ops SET op_type=?, manager=?, purpose=?, customer=?, executor=? WHERE src='group' AND msg_id=? AND status='new' AND op_type=?",
                         (kind, r[3], r[4], r[6], r[7], r[0], UNDEFINED))
    conn.commit()
    return n


def _rows(conn) -> list[dict]:
    conn.row_factory = __import__("sqlite3").Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM cash_ops ORDER BY received_at DESC, id DESC")]
    try:     # имя менеджера как в CRM (загрузчик сопоставляет отправителя по телефону), а не как в телефонной книге владельца
        crm = {r[0]: r[1] for r in conn.execute("SELECT name, crm_name FROM tg_senders WHERE crm_name != ''")}
    except Exception:   # noqa: BLE001 — таблицы ещё нет
        crm = {}
    for r in rows:
        r["manager_tg"] = r.get("manager") or ""
        if r["manager_tg"] in crm:
            r["manager"] = crm[r["manager_tg"]]
    return rows


def _get(conn, oid: int) -> dict:
    conn.row_factory = __import__("sqlite3").Row
    r = _one(conn, "SELECT * FROM cash_ops WHERE id = ?", (oid,))
    if not r:
        raise _UserError("Операция не найдена")
    return dict(r)


@router.get("/payments/cash", response_class=HTMLResponse)
def cash_page(request: Request):
    """Страница «Наличные»: приходы из группы «ЗАЛОГИ 2.0» и привязка их к сделкам (одна страница, без отдельной вкладки)."""
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return TEMPLATES.TemplateResponse("cash_bind.html", {"request": request, "base": base, "mode": _mode(request.app.state.settings)})


OUT_OVERDUE_DAYS = 14        # залог исполнителю отправлен, а возврата нет дольше этого срока — подсвечиваем


NOTES_SCHEMA = """CREATE TABLE IF NOT EXISTS zalogi_notes (
  msg_id INTEGER PRIMARY KEY, comment TEXT DEFAULT '', archived INTEGER DEFAULT 0, archive_reason TEXT DEFAULT '', by_user TEXT DEFAULT '', at TEXT)"""


def _out_rows(conn) -> list[dict]:
    """Просьбы менеджеров выплатить залог/оплату исполнителю (группа «ЗАЛОГИ 2.0»): запрошено → отправлено кассиром («✅») → залог возвращён."""
    import sqlite3
    from datetime import datetime, timedelta, timezone
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM zalogi_out ORDER BY requested_at DESC, msg_id DESC")]
        crm = {r[0]: r[1] for r in conn.execute("SELECT name, crm_name FROM tg_senders WHERE crm_name != ''")}
    except Exception:   # noqa: BLE001 — таблиц ещё нет (передача из Амстердама не запускалась)
        return []
    conn.execute(NOTES_SCHEMA)
    notes = {r[0]: r for r in conn.execute("SELECT msg_id, comment, archived, archive_reason, by_user, at FROM zalogi_notes")}
    now = datetime.now(timezone(timedelta(hours=3)))
    for r in rows:
        n = notes.get(r["msg_id"])
        r["comment"], r["archived"], r["archive_reason"], r["note_by"], r["note_at"] = (n[1], bool(n[2]), n[3], n[4], n[5]) if n else ("", False, "", "", "")
        r["manager_tg"] = r.get("manager") or ""
        r["manager"] = crm.get(r["manager_tg"], r["manager_tg"])
        if r.get("returned_at"):
            r["state"] = "returned"
        elif not r.get("confirmed_at"):
            r["state"] = "requested"
        else:
            r["state"] = "sent"
        r["days"] = None
        r["overdue"] = False
        if r["kind"].startswith("Залог") and r["state"] == "sent":
            try:
                r["days"] = (now - datetime.fromisoformat(r["confirmed_at"])).days
                r["overdue"] = r["days"] > OUT_OVERDUE_DAYS
            except (TypeError, ValueError):
                pass
        r["link"] = f"https://t.me/c/1356949772/{r['msg_id']}"
        r.pop("text", None)
    return rows


@router.get("/payments/outgoing", response_class=HTMLResponse)
def outgoing_page(request: Request):
    """Страница «Исходящие»: залоги и оплаты исполнителям, которые менеджеры просят выплатить через кассу."""
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return TEMPLATES.TemplateResponse("cash_out.html", {"request": request, "base": base, "overdue_days": OUT_OVERDUE_DAYS})


@router.get("/payments/outgoing/api/rows")
def api_out(request: Request):
    return {"rows": _out_rows(_db(request.app.state.settings)), "overdue_days": OUT_OVERDUE_DAYS}


@router.post("/payments/outgoing/api/{msg_id}/note")
async def api_out_note(request: Request, msg_id: int):
    """Комментарий к залогу/оплате и перенос в архив («не возвратный»). Меняет только нашу таблицу заметок, в группу и CRM ничего не пишет; из архива можно вернуть."""
    body = await request.json()

    def go():
        conn = _db(request.app.state.settings)
        conn.execute(NOTES_SCHEMA)
        if not conn.execute("SELECT 1 FROM zalogi_out WHERE msg_id = ?", (msg_id,)).fetchone():
            raise _UserError("Такой просьбы нет")
        old = conn.execute("SELECT comment, archived, archive_reason FROM zalogi_notes WHERE msg_id = ?", (msg_id,)).fetchone()
        comment = (body["comment"] if "comment" in body else (old[0] if old else "")).strip()[:500]
        archived = int(bool(body["archived"])) if "archived" in body else (old[1] if old else 0)
        reason = (body.get("archive_reason") or "").strip()[:200] if archived else ""
        if archived and not (comment or reason):
            raise _UserError("Для архива напишите комментарий: почему залог не возвратный.")
        conn.execute("INSERT OR REPLACE INTO zalogi_notes (msg_id, comment, archived, archive_reason, by_user, at) VALUES (?,?,?,?,?,?)",
                     (msg_id, comment, archived, reason, (body.get("user") or "")[:60], _now()))
        conn.commit()
        return {"ok": True}
    return await _run(request, go)


@router.get("/payments/cash/bind")
def old_bind_tab(request: Request):
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return RedirectResponse(f"{base}/payments/cash", status_code=303)


@router.get("/payments/cash/api/ops")
def api_ops(request: Request):
    s = request.app.state.settings
    conn = _db(s)
    _ensure(conn)
    sync_group(conn, _since(s))
    return {"rows": _rows(conn), "mode": _mode(s), "since": _since(s)}


CASH_DEAL_PAGES = 4        # сколько страниц (по 50) свежих наличных сделок читаем: ~200 последних


def _recent_cash_deals(cl) -> list[dict]:
    """Свежие сделки с формой оплаты «Нал» (отбор делает сама CRM: filter[custom-11914]), по 120 секунд из памяти. У наличных сделок почти всегда нет компании,
    только контакт-частное лицо, поэтому искать их «по компании заказчика» нельзя (проверено 01.12.2026: у 22 из 22 свежих наличных сделок компании нет)."""
    def load():
        out: list[dict] = []
        for page in range(1, CASH_DEAL_PAGES + 1):
            d = cl.get("deals", per_page=50, sort="-created-at", include="stage,responsible,transport-type,company,contact",
                       **{"filter[custom-11914]": "Нал", "page[number]": page})
            inc = {(i["type"], i["id"]): i["attributes"] for i in d.get("included") or []}
            rows = d.get("data") or []
            out += [_deal_view(x, inc, set()) for x in rows]
            if len(rows) < 50:
                break
        return out
    return _cached(("cashdeals",), load, 120)


def _haystack(d: dict) -> str:
    return " ".join(str(d.get(k) or "") for k in ("number", "name", "client", "contact", "phone", "address", "manager", "transport", "stage")).lower()


@router.get("/payments/cash/api/deals")
def api_deals(request: Request, q: str = "", show_all: int = Query(0, alias="all"), amount: float = 0, mgr: str = ""):
    """Сделки для привязки. По умолчанию — только наличные: форма оплаты «НАЛ» и юр. лицо «ИП» (решение владельца 01.12.2026); искать можно по фамилии, телефону,
    номеру сделки, адресу, технике или не искать вовсе (покажутся последние). Сделки, у которых «Сумма З» (или остаток) равна сумме прихода, идут первыми.
    all=1 — все сделки компании по названию или ИНН (с пометкой, какие не наличные)."""
    q = q.strip()
    cl = _client(request.app.state.settings)
    if show_all:
        if len(q) < 3:
            return {"deals": [], "hidden": 0, "note": "Введите хотя бы 3 буквы названия компании или ИНН"}
        key = "filter[inn]" if re.fullmatch(r"\d{10,12}", q) else "filter[name]"
        comps = cl.get("companies", per_page=5, **{key: q}).get("data") or []
        deals = []
        for c in comps[:3]:
            for d in _company_deals(cl, c["id"], set(), limit=25):
                d["company_id"] = c["id"]
                d["cash"] = is_cash_deal(d.get("form_z"), d.get("org_z"))
                deals.append(d)
        deals.sort(key=lambda d: d.get("created") or "", reverse=True)
        return {"deals": deals[:40], "hidden": 0, "companies": [{"id": c["id"], "name": c["attributes"].get("name")} for c in comps]}
    pool = [dict(d) for d in _recent_cash_deals(cl)]
    cash = [d for d in pool if is_cash_deal(d.get("form_z"), d.get("org_z"))]
    words = [w for w in re.split(r"\s+", q.lower()) if w]
    found = [d for d in cash if all(w in _haystack(d) for w in words)] if words else cash
    for d in found:
        d["cash"] = True
        d["amount_match"] = bool(amount) and any(abs(float(v) - amount) < 0.005 for v in (d.get("total"), d.get("left")) if v)
    last = (mgr or "").strip().split(" ")[0].lower()      # фамилия менеджера из группы: его сделки (ответственный) идут первыми
    for d in found:
        d["mgr_match"] = bool(last) and last in str(d.get("manager") or "").lower()
    found.sort(key=lambda d: (not d["mgr_match"], not d["amount_match"], -(int(re.sub(r"\D", "", str(d.get("created") or "0")) or 0))))
    return {"deals": found[:40], "hidden": len(pool) - len(cash), "scanned": len(pool)}


def read_deal(cl, deal_id: str) -> dict:
    """Сделка из Synergy (только чтение): числа для расчёта и плательщик/получатель берём у CRM, а не со страницы (она могла устареть или быть подменена)."""
    d = cl.get(f"deals/{deal_id}", include="company,org-detail")
    x = d["data"]
    a, cu = x["attributes"], x["attributes"].get("customs") or {}
    rel = x.get("relationships") or {}
    inc = {(i["type"], str(i["id"])): i.get("attributes") or {} for i in d.get("included") or []}
    comp = ((rel.get("company") or {}).get("data") or {}).get("id")
    org = ((rel.get("org-detail") or {}).get("data") or {}).get("id")
    return {"id": str(x["id"]), "number": a.get("number"), "name": (a.get("name") or "").strip(), "paid": _num(cu.get(FIELD_PAID)) or 0.0,
            "total": _num(cu.get(FIELD_DEAL_SUM)) or 0.0, "hours_z": _num(cu.get(FIELD_HOURS_Z)), "rate_z": _num(cu.get(FIELD_RATE)),
            "company_id": str(comp) if comp else None, "org_id": str(org) if org else None,
            "form_z": _sel(cu.get(FIELD_FORM_Z)), "org_z": _sel(cu.get(FIELD_ORG_Z)),
            "client": (inc.get(("companies", str(comp))) or {}).get("name") or ""}


def delta_income(deal: dict) -> float:
    """Приход по дельте = «Часы З» × «Ставка З» сделки (= «Сумма З»: проверено на свежих сделках, совпадает копейка в копейку)."""
    h, r = deal.get("hours_z"), deal.get("rate_z")
    if not h or not r:
        raise _UserError("В сделке не заполнены «Часы З» или «Ставка З»: сумму прихода по дельте посчитать нельзя. Заполните их в CRM и повторите.")
    return round(float(h) * float(r), 2)


def marker(op: dict, suffix: str = "") -> str:
    return f"[нал {op['src']}{op['msg_id']}{(' ' + suffix) if suffix else ''}]"


def _at(received_at: str) -> str:
    """Время из группы (по Москве, без пояса) → формат Synergy."""
    t = (received_at or "")[:16]
    return f"{t}:00.000+03:00" if len(t) == 16 else received_at


def plan_payments(op: dict, deal: dict, bank_id: str = "", part: int = 0) -> dict:
    """Что создаём в Synergy для этой операции и что станет с «Суммой платежей» сделки. Чистая функция: ничего никуда не отправляет."""
    kind = op["op_type"]
    tag = {"Оплата": "", "Залог": "[ЗАЛОГ] ", "Дельта": "[ДЕЛЬТА] "}[kind]
    rel: dict = {"deal": {"data": {"type": "deals", "id": deal["id"]}}}
    if deal.get("company_id"):
        rel["payer"] = {"data": {"type": "companies", "id": deal["company_id"]}}
    if deal.get("org_id"):
        rel["receiver"] = {"data": {"type": "org-details", "id": deal["org_id"]}}
    if bank_id:   # Synergy (с 11.12.2026) требует «На счёт» и для наличных: 422 «Выберите счет»
        rel["receiver-bank-detail"] = {"data": {"type": "account-bank-details", "id": str(bank_id)}}
    base = {"direction": "income", "payment-type": "cash", "status": "executed", "operation-accounted-at": _at(op["received_at"]), "operation-created-at": _at(op["received_at"])}
    msuf = f"часть {part}" if part else ""
    ptxt = f" (часть платежа №{part})" if part else ""
    receipt = {**base, "amount": op["amount"], "description": f"{marker(op, msuf)} {tag}{op['purpose'] or ''}{ptxt}".strip()}
    paid_before = float(deal.get("paid") or 0)
    out: dict = {"receipt": {"attributes": receipt, "relationships": rel}}
    if kind == "Дельта":
        inc = delta_income(deal)
        out["income"] = {"attributes": {**base, "amount": inc, "description": f"{marker(op, 'приход')} Приход по дельте: {deal['hours_z']:g} ч × {deal['rate_z']:,.2f} ₽ (Часы З × Ставка З)".replace(",", " ")},
                         "relationships": rel}
        out["effect"] = {"paid_before": paid_before, "paid_after": paid_before + inc, "counts_as_payment": True, "deal_total": deal.get("total"),
                         "delta_income": inc, "hours_z": deal["hours_z"], "rate_z": deal["rate_z"], "delta_counted": False}
    else:
        counts = kind != "Залог"
        out["effect"] = {"paid_before": paid_before, "paid_after": paid_before + (op["amount"] if counts else 0), "counts_as_payment": counts, "deal_total": deal.get("total")}
    return out


def _existing(cl, deal_id: str, mark: str) -> str | None:
    """Платёж с нашей меткой уже есть в сделке (прошлая попытка могла дойти до CRM, хотя ответа мы не получили) — второй не создаём."""
    for p in deal_payments(cl, deal_id):
        if mark in str(p["attributes"].get("description") or ""):
            return str(p["id"])
    return None


def _create_once(cl, attrs: dict, rel: dict, mark: str, deal_id: str) -> str:
    found = _existing(cl, deal_id, mark)
    if found:
        return found
    try:
        return _create_payment(cl, attrs, rel, mark)
    except httpx.HTTPStatusError as exc:
        raise _UserError(f"Synergy не приняла платёж (ответ {exc.response.status_code}): {exc.response.text[:300]}") from exc


@router.post("/payments/cash/api/{oid}/bind")
async def api_bind(request: Request, oid: int):
    body = await request.json()

    def go():
        s = request.app.state.settings
        if _mode(s) == "off":
            raise _UserError("Привязка наличных выключена (DASH_CASH_BIND_MODE=off).")
        conn = _db(s)
        _ensure(conn)
        op = _get(conn, oid)
        if op["op_type"] not in BINDABLE:
            raise _UserError(f"«{op['op_type']}» к сделке не привязывается: " + ("сначала выберите признак операции." if op["op_type"] == UNDEFINED else "это только отметка."))
        parts_in = body.get("deals") or []
        if parts_in:      # разделение платежа между сделками (11.12.2026): каждая часть — отдельный платёж в своей сделке
            if op["op_type"] == "Дельта":
                raise _UserError("Дельту делить между сделками нельзя: приход считается по часам и ставке одной сделки.")
            if len(parts_in) > 10 or len({str(x.get("id")) for x in parts_in}) != len(parts_in):
                raise _UserError("Сделки в разделении не должны повторяться (не больше 10).")
            amounts = [round(float(x.get("amount") or 0), 2) for x in parts_in]
            if any(v <= 0 for v in amounts) or abs(sum(amounts) - float(op["amount"])) > 0.005:
                raise _UserError(f"Сумма частей ({sum(amounts):,.2f} ₽) должна равняться сумме прихода ({float(op['amount']):,.2f} ₽).".replace(",", " "))
        elif not (body.get("deal") or {}).get("id"):
            raise _UserError("Не выбрана сделка.")
        else:
            parts_in = [{"id": body["deal"]["id"], "amount": op["amount"]}]
            amounts = [float(op["amount"])]
        bank_id = str(getattr(s, "cash_bank_id", "") or "").strip()
        if not bank_id:
            raise _UserError("Synergy требует поле «На счёт» у платежа, а счёт для наличных не задан (настройка DASH_CASH_BANK_ID). Сообщите владельцу: нужен счёт/касса, на которую записывать наличные.")
        cl = _client(s)
        split = len(parts_in) > 1
        deals = [read_deal(cl, str(x["id"])) for x in parts_in]
        forced = ""
        for deal in deals:
            if not is_cash_deal(deal.get("form_z"), deal.get("org_z")):
                if not body.get("force"):
                    raise _UserError(f"Сделка №{deal.get('number')} не наличная: форма оплаты «{deal.get('form_z') or 'не указана'}», юр. лицо «{deal.get('org_z') or 'не указано'}». "
                                     "Наличные привязываются к сделкам с формой оплаты НАЛ и юр. лицом ИП. Если сделка выбрана верно, подтвердите привязку.")
                forced += f"привязано вручную к сделке №{deal.get('number')} не НАЛ/ИП (форма «{deal.get('form_z') or '—'}», юр. лицо «{deal.get('org_z') or '—'}»); "
        plans = [plan_payments({**op, "amount": amt}, d, bank_id, part=(i + 1 if split else 0)) for i, (d, amt) in enumerate(zip(deals, amounts))]   # дельта без часов/ставки отклоняется здесь, до всякой записи
        if conn.execute("UPDATE cash_ops SET status='binding' WHERE id=? AND status='new'", (oid,)).rowcount != 1:   # замок от двойного нажатия
            conn.rollback()
            raise _UserError("Эта операция уже привязывается или привязана. Обновите страницу.")
        conn.commit()
        deal = deals[0]
        dnum = ", ".join(str(d.get("number") or "") for d in deals)
        dname = deal["name"] if not split else "; ".join(d["name"] for d in deals)[:200]
        ids: dict[str, str] = {}
        try:
            for i, plan in enumerate(plans):
                key = f"part{i + 1}" if split else "receipt"
                msuf = f"часть {i + 1}" if split else ""
                ids[key] = _create_once(cl, plan["receipt"]["attributes"], plan["receipt"]["relationships"], marker(op, msuf), deals[i]["id"])
                if "income" in plan:
                    ids["income"] = _create_once(cl, plan["income"]["attributes"], plan["income"]["relationships"], marker(op, "приход"), deals[i]["id"])
        except _UserError:
            if ids:      # создана часть записей — оставляем как есть, отмена уберёт созданное
                conn.execute("UPDATE cash_ops SET status='partial', pay_ids=?, deal_id=?, deal_number=?, deal_name=?, sim=?, note=? WHERE id=?",
                             (json.dumps(ids), deal["id"], dnum, dname, json.dumps({"deal_ids": [d["id"] for d in deals]}),
                              ("создана только запись о дельте, приход не создан" if "income" not in ids and "receipt" in ids else "создана только часть платежей") + ": нажмите «Отменить привязку» и повторите", oid))
            else:
                conn.execute("UPDATE cash_ops SET status='new' WHERE id=?", (oid,))
            conn.commit()
            raise
        except _shadow.ShadowWriteBlocked:      # теневой копии писать в CRM нельзя: ничего не создано, операция снова «новая» (а не «частично, проверьте в CRM»)
            conn.execute("UPDATE cash_ops SET status='new' WHERE id=?", (oid,))
            conn.commit()
            raise
        except Exception as exc:   # noqa: BLE001 — неопределённый ответ: оставляем замок и сообщаем, проверить в CRM
            conn.execute("UPDATE cash_ops SET status='partial', pay_ids=?, deal_id=?, sim=?, note=? WHERE id=?",
                         (json.dumps(ids), deal["id"], json.dumps({"deal_ids": [d["id"] for d in deals]}),
                          f"неопределённый ответ CRM ({str(exc)[:120]}): проверьте платежи сделки и нажмите «Отменить привязку»", oid))
            conn.commit()
            raise
        sim = {"effect": plans[0]["effect"], "deal_ids": [d["id"] for d in deals],
               "parts": [{"deal_id": d["id"], "number": d.get("number"), "amount": amt, "effect": pl["effect"]} for d, amt, pl in zip(deals, amounts, plans)]}
        conn.execute("UPDATE cash_ops SET status='bound', deal_id=?, deal_number=?, deal_name=?, deal_client=?, bound_at=?, bound_by=?, sim=?, pay_ids=?, note=? WHERE id=?",
                     (deal["id"], dnum, dname, ("; ".join(d.get("client") or "" for d in deals) if split else deal.get("client") or ""), _now(), (body.get("user") or "не указано")[:60],
                      json.dumps(sim, ensure_ascii=False), json.dumps(ids), (forced + (f"платёж разделён между сделками: {dnum}" if split else "")) or None, oid))
        conn.commit()
        promote_new_deals(_client(s), conn, s, [d["id"] for d in deals], "привязка наличных", (body.get("user") or "")[:60])
        try:
            _queue_tail(conn, s, "", [d["id"] for d in deals], [])    # пересчёт «Суммы платежей» сделок в фоне
        except Exception:   # noqa: BLE001 — платёж уже создан; сумму досчитает таймер dashboard-deal-payments
            logger.exception("наличные: пересчёт суммы сделки %s", deal["id"])
        logger.info("наличные: %s %.2f ₽ (сообщение %s) → сделка %s, платежи %s, привязал %s", op["op_type"], op["amount"], op["msg_id"], deal["id"], ids, body.get("user"))
        return {"ok": True, "created": ids, "effect": plans[0]["effect"], "plan": plans[0], "parts": sim["parts"]}
    return await _run(request, go)


def _delete_payments(cl, op: dict, ids: dict) -> None:
    for kind, pid in ids.items():
        mark = marker(op, "приход" if kind == "income" else (f"часть {kind[4:]}" if kind.startswith("part") else ""))
        cur = cl.get(f"invoice-payments/{pid}")["data"]["attributes"]
        if mark not in str(cur.get("description") or ""):
            raise _UserError(f"Платёж {pid} не наш (нет метки {mark} в описании): удалять не буду, проверьте вручную.")
        code = _delete(cl, f"invoice-payments/{pid}")
        if code not in (200, 202, 204, 404):
            raise _UserError(f"Synergy не удалила платёж {pid} (ответ {code}). Платёж остался, привязка не отменена.")


@router.post("/payments/cash/api/{oid}/undo")
async def api_undo(request: Request, oid: int):
    def go():
        s = request.app.state.settings
        conn = _db(s)
        _ensure(conn)
        op = _get(conn, oid)
        ids = json.loads(op["pay_ids"]) if op.get("pay_ids") else {}
        deal_id = op.get("deal_id")
        try:
            deal_ids = json.loads(op.get("sim") or "{}").get("deal_ids") or ([deal_id] if deal_id else [])
        except Exception:   # noqa: BLE001
            deal_ids = [deal_id] if deal_id else []
        if ids:
            _delete_payments(_client(s), op, ids)
        conn.execute("UPDATE cash_ops SET status='new', deal_id=NULL, deal_number=NULL, deal_name=NULL, deal_client=NULL, bound_at=NULL, bound_by=NULL, sim=NULL, pay_ids=NULL, note=NULL WHERE id=?", (oid,))
        conn.commit()
        if deal_ids and ids:
            _queue_tail(conn, s, "", [str(x) for x in deal_ids], [])
        logger.info("наличные: привязка операции %s отменена, удалены платежи %s", oid, ids)
        return {"ok": True, "deleted": list(ids.values())}
    return await _run(request, go)


@router.post("/payments/cash/api/{oid}/offset")
async def api_offset(request: Request, oid: int):
    """Зачесть залог в оплату: у платежа метка [ЗАЛОГ] заменяется пометкой «залог зачтён в оплату» (теперь он входит в «Сумму платежей»), признак операции — «Оплата»."""
    def go():
        s = request.app.state.settings
        conn = _db(s)
        _ensure(conn)
        op = _get(conn, oid)
        if op["op_type"] != "Залог" or op["status"] != "bound":
            raise _UserError("Зачесть можно только привязанный залог.")
        ids_ = json.loads(op["pay_ids"])
        if "receipt" not in ids_:
            raise _UserError("Залог, разделённый между сделками, зачесть кнопкой нельзя: отмените привязку и привяжите заново обычным платежом.")
        pid = ids_["receipt"]
        cl = _client(s)
        desc = str(cl.get(f"invoice-payments/{pid}")["data"]["attributes"].get("description") or "")
        if "[ЗАЛОГ]" not in desc:
            raise _UserError("У платежа уже нет метки [ЗАЛОГ]: проверьте его в CRM.")
        cl.patch(f"invoice-payments/{pid}", {"data": {"type": "invoice-payments", "id": str(pid), "attributes": {"description": desc.replace("[ЗАЛОГ]", "(залог зачтён в оплату)", 1)}}})
        conn.execute("UPDATE cash_ops SET op_type='Оплата', note=COALESCE(note,'') || ? WHERE id=?", (f"залог зачтён в оплату {_now()}; ", oid))
        conn.commit()
        _queue_tail(conn, s, "", [op["deal_id"]], [])
        return {"ok": True}
    return await _run(request, go)


@router.post("/payments/cash/api/{oid}/kind")
async def api_kind(request: Request, oid: int):
    """Назначить признак операции вручную (менеджер не пояснил в группе): Оплата / Залог / Дельта / Возврат залога."""
    body = await request.json()

    def go():
        conn = _db(request.app.state.settings)
        _ensure(conn)
        op = _get(conn, oid)
        kind = body.get("kind")
        if kind not in KINDS:
            raise _UserError("Признак: Оплата, Залог, Дельта или Возврат залога.")
        if op["status"] != "new":
            raise _UserError("Признак меняется только у непривязанной операции (сначала отмените привязку).")
        conn.execute("UPDATE cash_ops SET op_type=?, note=COALESCE(note,'') || ? WHERE id=?", (kind, f"признак назначен вручную ({(body.get('user') or '')[:40]}); ", oid))
        conn.commit()
        return {"ok": True}
    return await _run(request, go)


@router.post("/payments/cash/api/{oid}/skip")
async def api_skip(request: Request, oid: int):
    """«Уже учтено»: приход не нужно привязывать (например, его раньше внесли вручную). Ничего в CRM не меняется; вернуть в работу можно."""
    body = await request.json()

    def go():
        conn = _db(request.app.state.settings)
        _ensure(conn)
        op = _get(conn, oid)
        if op["status"] != "new":
            raise _UserError("Пропустить можно только непривязанный приход.")
        why = (body.get("reason") or "уже учтено").strip()[:120]
        conn.execute("UPDATE cash_ops SET status='skipped', note=? , bound_by=?, bound_at=? WHERE id=?", (f"пропущено: {why}", (body.get("user") or "")[:60], _now(), oid))
        conn.commit()
        return {"ok": True}
    return await _run(request, go)


@router.post("/payments/cash/api/{oid}/unskip")
async def api_unskip(request: Request, oid: int):
    def go():
        conn = _db(request.app.state.settings)
        _ensure(conn)
        op = _get(conn, oid)
        if op["status"] != "skipped":
            raise _UserError("Приход не пропущен.")
        conn.execute("UPDATE cash_ops SET status='new', note=NULL, bound_by=NULL, bound_at=NULL WHERE id=?", (oid,))
        conn.commit()
        return {"ok": True}
    return await _run(request, go)
