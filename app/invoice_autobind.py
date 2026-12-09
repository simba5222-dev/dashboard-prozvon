"""Автопривязка счёта 1С к сделке по запросу менеджера (09.12.2026, просьба владельца).

Менеджер нажал «Запросить счёт» → в запросе (invoice_requests) и в поле сделки «сумма счета» лежит сумма, ИНН клиента, адрес объекта
и дата начала работ. Помощник выставил счёт в 1С → он появился в Synergy без сделки (inv_cache.deal_id пуст). Привязываем сами, но
ТОЛЬКО когда сошлось всё:
  1. ИНН плательщика счёта = ИНН клиента в запросе;
  2. сумма счёта = сумма запроса (до 0,50 ₽);
  3. адрес: в тексте строк счёта 1С есть улица/место из адреса объекта в запросе, и номера домов не противоречат;
  4. дата: дата работ в строке счёта = «Начало работ» запроса (или входит в указанный в строке период);
  5. подходящий счёт один, и он подходит ровно одному запросу.
Не сошлось одно из условий 3–5 при верных ИНН и сумме — привязку не делаем, помощникам в группу уходит «похоже на запрос №…, но …».
Режимы `DASH_INVOICE_AUTOBIND`: off | show (план владельцу, в CRM ничего) | on (привязывает тем же `payments_ui._inv_set_deal`,
что и кнопка; дальше срабатывает автосчёт и отправка менеджеру).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

SUM_EPS = 0.5
DAYS = 14
STOP = {"улица", "ул", "переулок", "пер", "проспект", "просп", "пр", "шоссе", "набережная", "наб", "бульвар", "бул", "площадь", "пл", "проезд",
        "город", "санкт", "петербург", "области", "область", "ленинградская", "дом", "литер", "литера", "лит", "корпус", "корп", "строение",
        "стр", "район", "муниципальный", "округ", "поселок", "посёлок", "деревня", "россия", "пос", "тер", "территория", "квартал", "участок",
        "услуги", "работы", "аренда", "автокран", "автовышка", "манипулятор", "экскаватор", "погрузчик"}
DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")


def _tokens(text: str) -> set[str]:
    t = DATE_RE.sub(" ", (text or "").lower().replace("ё", "е"))
    return {w[:5] for w in re.findall(r"[а-я]{3,}", t) if w not in STOP}


def _numbers(text: str) -> set[str]:
    t = DATE_RE.sub(" ", text or "")
    t = re.sub(r"\b\d{6}\b", " ", t)       # почтовый индекс
    return set(re.findall(r"\d+", t))


def _dates(text: str) -> list[date]:
    out = []
    for d, m, y in DATE_RE.findall(text or ""):
        try:
            out.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return out


def check_address(request_address: str, invoice_text: str) -> str | None:
    """None — адрес сходится; иначе причина."""
    rt, it = _tokens(request_address), _tokens(invoice_text)
    if not rt:
        return "в запросе нет понятного адреса объекта"
    if not it:
        return "в строках счёта нет адреса"
    if not (rt & it):
        return f"адрес не совпал (в запросе «{request_address[:70]}», в счёте «{invoice_text[:70]}»)"
    rn, inn = _numbers(request_address), _numbers(invoice_text)
    if rn and inn and not (rn & inn):
        return f"номер дома не совпал (в запросе {', '.join(sorted(rn))}, в счёте {', '.join(sorted(inn))})"
    return None


def check_dates(start: date | None, invoice_text: str) -> str | None:
    if not start:
        return "в запросе нет даты начала работ"
    ds = _dates(invoice_text)
    if not ds:
        return "в строках счёта нет даты работ"
    if len(ds) == 1:
        return None if ds[0] == start else f"дата работ в счёте {ds[0]:%d.%m.%Y}, а начало работ в запросе {start:%d.%m.%Y}"
    lo, hi = min(ds), max(ds)
    return None if lo <= start <= hi else f"период в счёте {lo:%d.%m.%Y}–{hi:%d.%m.%Y}, а начало работ в запросе {start:%d.%m.%Y}"


def parse_request(text: str) -> dict[str, Any]:
    inn = re.search(r"ИНН\s*:?\s*(\d{10,12})", text or "")
    addr = re.search(r"Адрес объекта:\s*(.+)", text or "")
    st = re.search(r"Начало работ:\s*(\d{1,2}\.\d{1,2}\.\d{4})", text or "")
    number = re.search(r"по сделке №\s*(\d+)", text or "")
    return {"inn": inn.group(1) if inn else "", "address": addr.group(1).strip() if addr else "",
            "start": (_dates(st.group(1)) or [None])[0] if st else None, "deal_number": number.group(1) if number else ""}


def _invoice_text(conn: sqlite3.Connection, number: str) -> str:
    row = conn.execute("SELECT data FROM onec_invoice_json WHERE number = ?", (number,)).fetchone()
    if not row:
        return ""
    try:
        return " ; ".join(str(x.get("text") or "") for x in json.loads(row[0] if not isinstance(row, sqlite3.Row) else row["data"]).get("lines", []))
    except Exception:  # noqa: BLE001
        return ""


def plan(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    """Список решений: {'kind': 'bind'|'review', 'inv_id', 'inv_number', 'deal_id', 'deal_number', 'request_id', 'amount', 'why': [...]}.
    Каждому счёту и каждому запросу — не больше одной записи. Ничего не пишет."""
    conn.row_factory = sqlite3.Row
    now = now or datetime.utcnow()
    since = (now - timedelta(days=DAYS)).strftime("%Y-%m-%dT00:00:00")
    # по сделке берём последний запрос; сделку, где уже есть неоплаченный привязанный счёт на ту же сумму, не трогаем
    reqs: dict[str, sqlite3.Row] = {}
    for r in conn.execute("SELECT * FROM invoice_requests WHERE kind='invoice' AND status='sent' AND created_at >= ? ORDER BY id", (since,)):
        reqs[str(r["deal_id"])] = r
    invs = conn.execute("SELECT * FROM inv_cache WHERE deal_id IS NULL AND status != 'paid' AND issued >= ?", ((now - timedelta(days=DAYS)).strftime("%Y-%m-%d"),)).fetchall()
    cand: dict[str, list[tuple[sqlite3.Row, sqlite3.Row]]] = {}   # inv_id → [(запрос, счёт)]
    by_req: dict[str, list[sqlite3.Row]] = {}
    for deal_id, r in reqs.items():
        try:
            total = float(r["total"])
        except (TypeError, ValueError):
            continue
        info = parse_request(r["text"])
        if not info["inn"] or total <= 0:
            continue
        if conn.execute("SELECT 1 FROM inv_cache WHERE deal_id = ? AND abs(amount - ?) < ? AND status != 'paid'", (deal_id, total, SUM_EPS)).fetchone():
            continue                                   # счёт на эту сумму по сделке уже привязан
        for i in invs:
            if re.sub(r"\D", "", str(i["payer_inn"] or "")) == info["inn"] and abs(float(i["amount"] or 0) - total) < SUM_EPS \
                    and (i["issued"] or "") >= r["created_at"][:10]:
                cand.setdefault(i["id"], []).append((r, i))
                by_req.setdefault(deal_id, []).append(i)
    out: list[dict[str, Any]] = []
    for inv_id, pairs in cand.items():
        i = pairs[0][1]
        base = {"inv_id": inv_id, "inv_number": i["number"], "amount": float(i["amount"] or 0), "payer": i["payer_name"] or ""}
        if len(pairs) > 1:
            out.append({**base, "kind": "review", "deal_id": None, "deal_number": "", "request_id": None,
                        "why": ["подходит под несколько запросов: " + ", ".join(f"№{p[0]['id']}" for p in pairs)]})
            continue
        r = pairs[0][0]
        deal_id, info = str(r["deal_id"]), parse_request(r["text"])
        why = []
        if len(by_req.get(deal_id, [])) > 1:
            why.append("по этому запросу подходит несколько счетов: " + ", ".join(x["number"] for x in by_req[deal_id]))
        text = _invoice_text(conn, i["number"])
        for bad in (check_address(info["address"], text), check_dates(info["start"], text)):
            if bad:
                why.append(bad)
        out.append({**base, "kind": "review" if why else "bind", "deal_id": deal_id, "deal_number": info["deal_number"], "request_id": r["id"], "why": why})
    return out


SCHEMA = "CREATE TABLE IF NOT EXISTS invoice_autobind_log (inv_id TEXT NOT NULL, deal_id TEXT NOT NULL DEFAULT '', at TEXT NOT NULL, mode TEXT, result TEXT, note TEXT, PRIMARY KEY (inv_id, deal_id))"
