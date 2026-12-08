"""Централизованные заказчики (ЦЗ): список ведётся здесь (08.12.2026, решение владельца), плюс их счета и платежи в одном разделе.

Список раньше был файлом data/cz_list.json (83 компании, по ИНН). При первом открытии он переносится в таблицу `cz_companies`; дальше правится на странице:
добавить, изменить, убрать (убранные остаются в таблице с пометкой — можно вернуть). Счета и платежи берутся из копий `inv_cache` / `pay_cache` по ИНН плательщика.
Страница ничего не пишет в CRM.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.payments_ui import TEMPLATES, _db, _now, _run, _UserError

logger = logging.getLogger(__name__)
router = APIRouter()

SCHEMA = """CREATE TABLE IF NOT EXISTS cz_companies (
  inn TEXT PRIMARY KEY, name TEXT NOT NULL, full_name TEXT DEFAULT '', spb REAL, rop REAL, msk REAL, date_from TEXT, date_to TEXT,
  comment TEXT DEFAULT '', active INTEGER DEFAULT 1, added_by TEXT DEFAULT '', added_at TEXT, changed_by TEXT DEFAULT '', changed_at TEXT)"""
SEED = Path(__file__).resolve().parents[1] / "data" / "cz_list.json"


def _inn(v: str) -> str:
    return re.sub(r"\D", "", v or "")


def _ensure(conn) -> None:
    conn.execute(SCHEMA)
    if conn.execute("SELECT COUNT(*) FROM cz_companies").fetchone()[0] == 0 and SEED.exists():
        for x in json.loads(SEED.read_text(encoding="utf-8")):
            inn = _inn(str(x.get("inn")))
            if inn:
                conn.execute("INSERT OR IGNORE INTO cz_companies (inn,name,full_name,spb,rop,msk,date_from,date_to,comment,active,added_by,added_at) VALUES (?,?,?,?,?,?,?,?,?,1,?,?)",
                             (inn, x.get("name1c") or x.get("full") or inn, x.get("full") or "", x.get("spb"), x.get("rop"), x.get("msk"), x.get("from"), x.get("to"),
                              x.get("comment") or "", "перенос из файла", _now()))
    conn.commit()


def cz_inns(conn) -> set[str]:
    """ИНН действующих ЦЗ — для других страниц и скриптов."""
    _ensure(conn)
    return {r[0] for r in conn.execute("SELECT inn FROM cz_companies WHERE active = 1")}


@router.get("/payments/cz", response_class=HTMLResponse)
def cz_page(request: Request):
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return TEMPLATES.TemplateResponse("cz.html", {"request": request, "base": base})


@router.get("/payments/cz/api/companies")
def api_companies(request: Request):
    conn = _db(request.app.state.settings)
    _ensure(conn)
    rows = [dict(r) for r in conn.execute("SELECT * FROM cz_companies ORDER BY active DESC, name")]
    inv = {r[0]: r for r in conn.execute("SELECT payer_inn, COUNT(*), COALESCE(SUM(amount),0), COALESCE(SUM(CASE WHEN status != 'paid' THEN balance ELSE 0 END),0), "
                                         "SUM(status != 'paid') FROM inv_cache GROUP BY payer_inn")}
    pay = {r[0]: r for r in conn.execute("SELECT payer_inn, COUNT(*), COALESCE(SUM(amount),0), MAX(op_at) FROM pay_cache WHERE direction='income' GROUP BY payer_inn")}
    for r in rows:
        i, p = inv.get(r["inn"]), pay.get(r["inn"])
        r.update(inv_n=i[1] if i else 0, inv_sum=i[2] if i else 0, inv_debt=i[3] if i else 0, inv_open=i[4] if i else 0,
                 pay_n=p[1] if p else 0, pay_sum=p[2] if p else 0, pay_last=(p[3] or "")[:10] if p else "")
    return {"rows": rows}


def _fields(body: dict) -> dict:
    inn = _inn(body.get("inn") or "")
    if len(inn) not in (9, 10, 12):
        raise _UserError("ИНН должен состоять из 10 или 12 цифр.")
    name = (body.get("name") or "").strip()
    if not name:
        raise _UserError("Укажите название компании.")

    def pct(k):
        v = body.get(k)
        if v in (None, ""):
            return None
        try:
            x = float(str(v).replace(",", ".").replace("%", ""))
        except ValueError:
            raise _UserError("Проценты — числом, например 20.") from None
        return x / 100 if x > 1 else x
    return dict(inn=inn, name=name[:200], full_name=(body.get("full_name") or "").strip()[:200], spb=pct("spb"), rop=pct("rop"), msk=pct("msk"),
                comment=(body.get("comment") or "").strip()[:1000])


@router.post("/payments/cz/api/save")
async def api_save(request: Request):
    """Добавить компанию или изменить (по ИНН)."""
    body = await request.json()

    def go():
        conn = _db(request.app.state.settings)
        _ensure(conn)
        f, who = _fields(body), (body.get("user") or "")[:60]
        old = conn.execute("SELECT active FROM cz_companies WHERE inn = ?", (f["inn"],)).fetchone()
        if old:
            conn.execute("UPDATE cz_companies SET name=?, full_name=?, spb=?, rop=?, msk=?, comment=?, active=1, changed_by=?, changed_at=? WHERE inn=?",
                         (f["name"], f["full_name"], f["spb"], f["rop"], f["msk"], f["comment"], who, _now(), f["inn"]))
        else:
            conn.execute("INSERT INTO cz_companies (inn,name,full_name,spb,rop,msk,comment,active,added_by,added_at) VALUES (?,?,?,?,?,?,?,1,?,?)",
                         (f["inn"], f["name"], f["full_name"], f["spb"], f["rop"], f["msk"], f["comment"], who, _now()))
        conn.commit()
        logger.info("ЦЗ: %s %s (%s)", "изменена" if old else "добавлена", f["name"], who)
        return {"ok": True, "new": not old}
    return await _run(request, go)


@router.post("/payments/cz/api/active")
async def api_active(request: Request):
    """Убрать из списка ЦЗ или вернуть (данные остаются)."""
    body = await request.json()

    def go():
        conn = _db(request.app.state.settings)
        _ensure(conn)
        inn = _inn(body.get("inn") or "")
        if not conn.execute("SELECT 1 FROM cz_companies WHERE inn = ?", (inn,)).fetchone():
            raise _UserError("Компании нет в списке.")
        conn.execute("UPDATE cz_companies SET active=?, changed_by=?, changed_at=? WHERE inn=?", (1 if body.get("active") else 0, (body.get("user") or "")[:60], _now(), inn))
        conn.commit()
        return {"ok": True}
    return await _run(request, go)


@router.get("/payments/cz/api/invoices")
def api_invoices(request: Request, inn: str = "", status: str = "all", q: str = "", since: str = "", until: str = ""):
    conn = _db(request.app.state.settings)
    _ensure(conn)
    w, p = ["payer_inn IN (SELECT inn FROM cz_companies WHERE active = 1)"], []
    if inn:
        w.append("payer_inn = ?"); p.append(_inn(inn))
    if status == "unpaid":
        w.append("status != 'paid'")
    elif status == "paid":
        w.append("status = 'paid'")
    if q:
        w.append("(ulower(number) LIKE ? OR ulower(purpose) LIKE ? OR ulower(manager) LIKE ? OR ulower(deal_name) LIKE ?)"); p += [f"%{q.lower()}%"] * 4
    if since:
        w.append("issued >= ?"); p.append(since)
    if until:
        w.append("issued < ?"); p.append(until + "T99")
    where = " AND ".join(w)
    rows = [dict(r) for r in conn.execute(f"SELECT id, number, issued, amount, balance, status, payer_name, payer_inn, deal_number, deal_name, manager, purpose, org FROM inv_cache WHERE {where} ORDER BY issued DESC LIMIT 500", p)]
    t = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(amount),0), COALESCE(SUM(CASE WHEN status != 'paid' THEN balance ELSE 0 END),0) FROM inv_cache WHERE {where}", p).fetchone()
    return {"rows": rows, "total": t[0], "sum_amount": t[1], "sum_debt": t[2]}


@router.get("/payments/cz/api/payments")
def api_payments(request: Request, inn: str = "", q: str = "", since: str = "", until: str = "", linked: str = "all"):
    conn = _db(request.app.state.settings)
    _ensure(conn)
    w, p = ["direction = 'income'", "payer_inn IN (SELECT inn FROM cz_companies WHERE active = 1)"], []
    if inn:
        w.append("payer_inn = ?"); p.append(_inn(inn))
    if linked == "yes":
        w.append("deal_id IS NOT NULL")
    elif linked == "no":
        w.append("deal_id IS NULL")
    if q:
        w.append("(ulower(purpose) LIKE ? OR ulower(doc1c) LIKE ? OR ulower(deal_name) LIKE ? OR CAST(deal_number AS TEXT) = ?)"); p += [f"%{q.lower()}%"] * 3 + [q.strip()]
    if since:
        w.append("op_at >= ?"); p.append(since)
    if until:
        w.append("op_at < ?"); p.append(until + "T99")
    where = " AND ".join(w)
    rows = [dict(r) for r in conn.execute(f"SELECT id, number, op_at, amount, status, payer_name, payer_inn, deal_number, deal_name, purpose, doc1c, invoice_number FROM pay_cache WHERE {where} ORDER BY op_at DESC LIMIT 500", p)]
    t = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(amount),0), COALESCE(SUM(CASE WHEN deal_id IS NULL THEN amount ELSE 0 END),0) FROM pay_cache WHERE {where}", p).fetchone()
    return {"rows": rows, "total": t[0], "sum_amount": t[1], "sum_unlinked": t[2]}
