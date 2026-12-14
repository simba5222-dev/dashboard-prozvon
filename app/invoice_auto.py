"""Автосчёт (01.12.2026): после того как помощник привязал счёт к сделке, система сама собирает PDF по данным 1С и отправляет в MAX.

Режимы `DASH_INVOICE_AUTO`:
  off  — ничего не делает (по умолчанию);
  show — «показ»: PDF собирается, проверки делаются, но файл уходит ТОЛЬКО владельцу (`period_notify_user`), менеджеру — нет, в CRM ничего не пишется.
  live — «боевой» (включён по слову владельца 08.12.2026): если все проверки прошли и у менеджера подключён MAX — PDF уходит менеджеру, копия владельцу; если хоть одна
         проверка не прошла или MAX у менеджера нет — менеджеру ничего, владельцу отчёт с причиной (счёт отправляет помощник вручную). В CRM по-прежнему ничего не пишется.

Данные счёта 1С берутся из таблицы `onec_invoice_json`: её каждые 10 минут пополняет выгрузка счетов (`scripts/pull_1c_invoices.sh`, под agent: ключ ssh
к офису только у него), а сервис дашборда (под claude) по ssh ходить не может. Счёт старше глубины выгрузки → «нет данных 1С», ручной путь остаётся.
Ничего не угадываем: нет образца организации, адреса, единицы, не сошлись сумма или ИНН — это видно владельцу, а при боевом режиме автоотправки не будет.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app import invoice_pdf as ip

logger = logging.getLogger(__name__)
OUT_DIR = Path(__file__).resolve().parents[1] / "data" / "invoices_auto"

SCHEMA = """
CREATE TABLE IF NOT EXISTS onec_invoice_json (number TEXT PRIMARY KEY, ref TEXT, date TEXT, data TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_invoices (inv_id TEXT NOT NULL, deal_id TEXT NOT NULL, number TEXT, status TEXT NOT NULL, note TEXT, file TEXT, user TEXT, at TEXT NOT NULL,
                                          PRIMARY KEY (inv_id, deal_id));
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def store(conn: sqlite3.Connection, invoices: list[dict]) -> int:
    """Сохранить выгрузку счетов 1С (обновляет уже известные: счёт могли поправить в 1С)."""
    ensure(conn)
    n = 0
    for x in invoices:
        if not x.get("number"):
            continue
        conn.execute("INSERT OR REPLACE INTO onec_invoice_json (number, ref, date, data, at) VALUES (?,?,?,?,?)",
                     (x["number"], x.get("ref"), x.get("date"), json.dumps(x, ensure_ascii=False), _now()))
        n += 1
    conn.commit()
    return n


def _rel(res: dict, name: str) -> str | None:
    d = ((res.get("relationships") or {}).get(name) or {}).get("data")
    return str(d["id"]) if isinstance(d, dict) and d.get("id") else None


def _digits(x: Any) -> str:
    return re.sub(r"\D", "", str(x or ""))


def process(conn: sqlite3.Connection, client: Any, send: Callable[[str, Path, str], None], iid: str, deal_id: str, user: str, mode: str,
            owner: str, max_id_of_manager: Callable[[str, str], int | None] | None = None, force: bool = False) -> dict:
    """Одна привязка счёта к сделке → PDF + проверки + отправка владельцу. Возвращает итог (для журнала и тестов), исключений наружу не бросает.
    `send(owner, pdf, text)` — отправка файла в MAX; `max_id_of_manager(synergy_user_id, crm_name)` — подключён ли у менеджера MAX."""
    ensure(conn)
    done = conn.execute("SELECT status FROM auto_invoices WHERE inv_id=? AND deal_id=?", (iid, str(deal_id))).fetchone()
    if done and done[0] in ("shown", "problem", "sent") and not force:
        return {"status": "dup", "note": "уже обрабатывали"}

    def finish(status: str, note: str, number: str = "", file: str = "") -> dict:
        conn.execute("INSERT OR REPLACE INTO auto_invoices (inv_id, deal_id, number, status, note, file, user, at) VALUES (?,?,?,?,?,?,?,?)",
                     (iid, str(deal_id), number, status, note, file, user, _now()))
        conn.commit()
        return {"status": status, "note": note, "number": number, "file": file}

    inv = conn.execute("SELECT number, amount, payer_inn, payer_name, issued FROM inv_cache WHERE id = ?", (iid,)).fetchone()
    if not inv or not inv[0]:
        return finish("skipped", "у счёта нет номера 1С (не из выгрузки 1С?)")
    number, syn_amount, syn_inn = inv[0], float(inv[1] or 0), _digits(inv[2])
    row = conn.execute("SELECT data FROM onec_invoice_json WHERE number = ?", (number,)).fetchone()
    if not row:
        return finish("no_data", "в выгрузке 1С этого счёта нет (старше глубины выгрузки или не проведён)", number)
    data = json.loads(row[0])
    org = ip.orgs().get(str(data.get("org_inn")))
    if not org:
        return finish("skipped", f"для организации «{data.get('org_name')}» нет образца: автоматика не работает, счёт отправляет помощник", number)

    problems: list[str] = []
    checks: list[str] = []
    if abs(float(data.get("amount") or 0) - syn_amount) > 0.01:
        problems.append(f"сумма в 1С {ip.money(data.get('amount'))} не равна сумме счёта в Synergy {ip.money(syn_amount)}")
    else:
        checks.append("сумма 1С = сумма в Synergy")

    deal = client.get(f"deals/{deal_id}", include="company,companies,responsible")
    res = deal.get("data") or {}
    inc = {(i["type"], str(i["id"])): i for i in deal.get("included") or []}
    comp = inc.get(("companies", _rel(res, "company") or ""), {}).get("attributes") or {}
    # ИНН клиента сделки: главная компания, любая из компаний сделки и поле «ИНН З» (у части сделок связь «company» пуста,
    # хотя компания в списке компаний и ИНН в поле заполнены верно — 14.12.2026, сделка №66868)
    cu = (res.get("attributes") or {}).get("customs") or {}
    deal_inns = {_digits(comp.get("inn")), _digits(cu.get("custom-16356"))}
    deal_inns |= {_digits((i.get("attributes") or {}).get("inn")) for (t_, _id), i in inc.items() if t_ == "companies"}
    deal_inns.discard("")
    if _digits(data.get("cp_inn")) and _digits(data.get("cp_inn")) in deal_inns:
        checks.append("ИНН плательщика = ИНН клиента сделки")
    else:
        problems.append(f"ИНН плательщика в 1С {data.get('cp_inn') or '—'}, а у клиента сделки {', '.join(sorted(deal_inns)) or '—'}")
    if syn_inn and syn_inn != _digits(data.get("cp_inn")):
        problems.append(f"ИНН плательщика в счёте Synergy {syn_inn} не совпадает с 1С {data.get('cp_inn')}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pdf = OUT_DIR / f"{re.sub(r'[^0-9A-Za-zА-Яа-я-]', '_', number)}.pdf"
    try:
        ip.render(data, pdf)
    except (ip.UnknownOrg, ip.MissingData) as e:
        return finish("skipped", f"PDF не собран: {e}. Счёт отправляет помощник", number)

    mgr_note = "ответственный по сделке не указан"
    fio = ""
    uid = _rel(res, "responsible")
    if uid:
        who = inc.get(("users", uid), {}).get("attributes") or {}
        fio = " ".join(x for x in (who.get("last-name"), who.get("first-name"), who.get("middle-name")) if x) or f"пользователь {uid}"
        has_max = bool(max_id_of_manager and max_id_of_manager(uid, fio))
        mgr_note = f"менеджер {fio}: MAX {'подключён, получил бы файл' if has_max else 'НЕ подключён, файл не дошёл бы'}"
        if not has_max:
            problems.append(f"у менеджера {fio} не подключён MAX")
    deal_no = res.get("attributes", {}).get("number") or deal_id
    if mode == "live":
        mgr_id = max_id_of_manager(uid, fio) if (uid and max_id_of_manager) else None
        body = (f"Счёт № {ip.print_number(number)} от {ip.long_date(data['date'])}, {data.get('org_name')}\n"
                f"Покупатель: {data.get('cp_full_name') or data.get('cp_name')}, сумма {ip.money(data.get('amount'))}\n"
                f"Сделка № {deal_no} «{(res.get('attributes') or {}).get('name') or ''}»")
        if problems or not mgr_id:
            send(owner, pdf, "🧾 Автосчёт: менеджеру НЕ отправлен.\n" + body + f"\n{mgr_note}\n" + ("✅ " + "; ".join(checks) + "\n" if checks else "")
                 + ("⚠️ " + "\n⚠️ ".join(problems) if problems else "") + "\nСчёт отправляет помощник вручную.")
            return finish("problem", "; ".join(problems) or "нет MAX у менеджера", number, str(pdf))
        try:
            send(str(mgr_id), pdf, ("🧾 ИСПРАВЛЕННЫЙ счёт по вашей сделке (в 1С внесены изменения, прежний файл недействителен)\n" if force else "🧾 Счёт по вашей сделке (подготовлен автоматически по данным 1С)\n") + body + "\nЕсли что-то не так — напишите помощнику по счетам.")
        except Exception as e:   # noqa: BLE001 — менеджеру не дошло: владелец узнает, повторно слепо не шлём
            logger.exception("автосчёт: менеджеру не отправлено")
            send(owner, pdf, "🧾 Автосчёт: отправка менеджеру не удалась (" + str(e)[:150] + ").\n" + body + "\nОтправьте вручную.")
            return finish("send_failed", str(e)[:300], number, str(pdf))
        send(owner, pdf, ("🧾 Исправленный автосчёт отправлен менеджеру " if force else "🧾 Автосчёт отправлен менеджеру ") + fio + ".\n" + body + "\n✅ " + "; ".join(checks))
        return finish("sent", "отправлено менеджеру " + fio, number, str(pdf))
    text = (f"🧾 Автосчёт, режим показа. Менеджеру НЕ отправлено, в CRM ничего не записано.\n"
            f"Счёт № {ip.print_number(number)} от {ip.long_date(data['date'])}, {data.get('org_name')}\n"
            f"Покупатель: {data.get('cp_full_name') or data.get('cp_name')}, сумма {ip.money(data.get('amount'))}\n"
            f"Сделка № {res.get('attributes', {}).get('number') or deal_id} «{(res.get('attributes') or {}).get('name') or ''}», привязал: {user}\n"
            f"{mgr_note}\n"
            + ("✅ " + "; ".join(checks) if checks else "") + ("\n" if checks else "")
            + (("⚠️ " + "\n⚠️ ".join(problems) + "\nВ боевом режиме такой счёт автоматически не ушёл бы.") if problems else "В боевом режиме счёт ушёл бы менеджеру."))
    send(owner, pdf, text)
    return finish("problem" if problems else "shown", "; ".join(problems) or "ok", number, str(pdf))


def unsent_notice(conn: sqlite3.Connection, iid: str, deal_id: str, user: str, result: dict) -> str | None:
    """Текст для группы помощников, если менеджер счёт в MAX НЕ получил (автосчёт не собрался/не отправил). Привязка на странице «Счета»
    менеджеру файл сама не шлёт: без этого сообщения помощник думает, что всё ушло (09.12.2026, счёт БСБП-000423)."""
    st = result.get("status")
    if st in ("sent", "dup"):
        return None
    inv = conn.execute("SELECT number FROM inv_cache WHERE id=?", (iid,)).fetchone()
    number = (inv[0] if inv else None) or iid
    try:
        req = conn.execute("SELECT id, created_at FROM invoice_requests WHERE deal_id=? AND kind='invoice' AND status='sent' ORDER BY id DESC LIMIT 1", (str(deal_id),)).fetchone()
    except sqlite3.OperationalError:
        req = None
    why = {"shown": "автоотправка менеджерам пока в режиме показа", "off": "автоотправка выключена"}.get(st) or (result.get("note") or "автосчёт не собрался")
    text = f"⚠️ Счёт {number} привязан к сделке ({user}), но менеджеру в MAX он НЕ отправлен: {why}.\n"
    if req:
        text += f"Чтобы менеджер получил счёт, ответьте файлом счёта на сообщение запроса №{req[0]} по этой сделке ({str(req[1])[:16].replace('T', ' ')} UTC)."
    else:
        text += "Запроса счёта по этой сделке в группе не было — отправьте счёт менеджеру вручную."
    return text


def on_bound(settings: Any, iid: str, deal_id: Any, user: str) -> None:
    """Вызывается после привязки счёта к сделке (страница платежей). Работает в фоне и никогда не мешает ответу помощнику."""
    mode = getattr(settings, "invoice_auto", "off")
    if not deal_id:
        return
    threading.Thread(target=_run, args=(settings, iid, str(deal_id), user, mode), daemon=True, name="invoice-auto").start()


def _do(settings: Any, iid: str, deal_id: str, user: str, mode: str, force: bool = False) -> dict:
    """Собрать и отправить автосчёт; возвращает итог process(). Общее для привязки (фон) и повторной отправки."""
    from app.invoice_max import Max, manager_for_user, max_id_of
    from app.payments_ui import _client, _db
    conn = _db(settings)
    if mode not in ("show", "live"):
        return {"status": "off"}
    mx = Max(settings.max_token, settings.max_api)

    def send(owner: str, pdf: Path, text: str) -> None:
        token = mx.upload_file(pdf.name, pdf.read_bytes())
        mx.send_file(token, user_id=int(owner), text=text)

    def has_max(uid: str, fio: str) -> int | None:
        m = manager_for_user(conn, uid, fio)
        return max_id_of(conn, m[0]) if m else None

    r = process(conn, _client(settings), send, iid, deal_id, user, mode, settings.period_notify_user, has_max, force=force)
    logger.info("автосчёт%s по счёту %s, сделка %s: %s (%s)", " (повторно)" if force else "", iid, deal_id, r.get("status"), r.get("note"))
    return r


def resend(settings: Any, iid: str, deal_id: str, user: str) -> dict:
    """Повторная отправка менеджеру после правки счёта в 1С: берём свежую выгрузку, при расхождении суммы выравниваем счёт Synergy по 1С."""
    from app.payments_ui import _client, _db
    conn = _db(settings)
    ensure(conn)
    inv = conn.execute("SELECT number, amount FROM inv_cache WHERE id=?", (iid,)).fetchone()
    if not inv or not inv[0]:
        return {"status": "skipped", "note": "у счёта нет номера 1С"}
    row = conn.execute("SELECT data FROM onec_invoice_json WHERE number=?", (inv[0],)).fetchone()
    if not row:
        return {"status": "no_data", "note": "в выгрузке 1С этого счёта нет (старше трёх дней?) — нажмите «Обновить из 1С» и повторите"}
    amount = float(json.loads(row[0]).get("amount") or 0)
    if abs(amount - float(inv[1] or 0)) > 0.01:
        cl = _client(settings)
        cl.patch(f"invoices/{iid}", {"data": {"type": "invoices", "id": str(iid), "attributes": {"amount": amount}}})
        conn.execute("UPDATE inv_cache SET amount=? WHERE id=?", (amount, iid))
        conn.commit()
        logger.info("повторная отправка счёта %s: сумма в Synergy выровнена по 1С %s → %s", iid, inv[1], amount)
    return _do(settings, iid, str(deal_id), user, "live" if getattr(settings, "invoice_auto", "off") == "live" else getattr(settings, "invoice_auto", "off"), force=True)


def _run(settings: Any, iid: str, deal_id: str, user: str, mode: str) -> None:
    try:
        from app.payments_ui import _db
        conn = _db(settings)
        r = _do(settings, iid, deal_id, user, mode)
        text = unsent_notice(conn, iid, deal_id, user, r)
        if text and getattr(settings, "invoice_chat_id", "") and getattr(settings, "max_token", ""):
            from app.invoice_request import send_max
            send_max(settings.max_token, settings.max_api, settings.invoice_chat_id, text)
    except Exception:  # noqa: BLE001 — помощнику это не должно мешать
        logger.exception("автосчёт по счёту %s, сделка %s", iid, deal_id)
