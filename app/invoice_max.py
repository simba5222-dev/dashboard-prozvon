"""Счёт от помощника → ответственному менеджеру личным сообщением в MAX (25.11.2026).

Как это работает:
- Помощник отвечает на наше сообщение «Запрос счёта…» в группе файлом счёта. Раз в `GROUP_POLL_SEC` секунд
  читаем историю группы (бот там админ), находим ответы с файлом на наши сообщения (`invoice_requests.max_mid`)
  и по сделке определяем ответственного менеджера.
- Менеджер один раз пишет боту в личку и выбирает себя из списка (`bot_started`, кнопки `reg:<логин>`):
  так мы узнаём его MAX-аккаунт (`manager_max`). Раньше связи «менеджер ↔ MAX» у нас не было.
- Файл уходит менеджеру по токену вложения. Если менеджер ещё не подключил бота, счёт ждёт (`pending`) и уходит сам,
  как только он подключится; помощнику в группе бот сообщает, что произошло.

Повторная доставка исключена: строка `invoice_files` создаётся один раз на сообщение с файлом (ключ — его mid),
статус `sent` ставим только после успешного ответа MAX.
"""
from __future__ import annotations

import logging
import re
import ssl
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from app.invoice_request import CA_BUNDLE, one

logger = logging.getLogger("invoice_max")
GROUP_POLL_SEC = 10
SCHEMA = """
CREATE TABLE IF NOT EXISTS manager_max (
    max_user_id INTEGER PRIMARY KEY,
    vats_login TEXT NOT NULL,
    name TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_files (
    file_mid TEXT PRIMARY KEY,
    request_id INTEGER,
    deal_id TEXT,
    filename TEXT,
    token TEXT,
    manager_login TEXT,
    status TEXT NOT NULL,            -- new | pending (проверен, ждёт отправки) | sent | rejected | failed
    error TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS max_state (key TEXT PRIMARY KEY, value TEXT);
"""


class Max:
    def __init__(self, token: str, api: str) -> None:
        verify: str | bool = str(CA_BUNDLE) if CA_BUNDLE.exists() else True
        self.verify = verify
        self.api = api.rstrip("/")
        self.c = httpx.Client(timeout=35.0, verify=verify, headers={"Authorization": token})

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        r = self.c.request(method, f"{self.api}{path}", params={k: v for k, v in (params or {}).items() if v is not None},
                           json=body)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            raise RuntimeError(f"MAX {path}: HTTP {r.status_code} {data}")
        return data

    def upload_file(self, filename: str, blob: bytes) -> str:
        """Загрузить файл в MAX, вернуть токен вложения (файл ещё обрабатывается — отправку повторяем в send_file)."""
        init = self.call("POST", "/uploads", {"type": "file"})
        ctx = ssl.create_default_context()           # обычные сертификаты + Минцифры: хост загрузки может быть любым
        if CA_BUNDLE.exists():
            ctx.load_verify_locations(str(CA_BUNDLE))
        r = httpx.post(init["url"], files={"data": (filename, blob)}, timeout=120.0, verify=ctx)
        data = r.json() if r.content else {}
        token = data.get("token") or init.get("token")
        if not token:
            raise RuntimeError(f"MAX не вернул токен файла: {data}")
        return str(token)

    def send_file(self, token: str, *, tries: int = 6, extra: list | None = None, **kw: Any) -> dict:
        for i in range(tries):
            try:
                return self.send(attachments=[{"type": "file", "payload": {"token": token}}, *(extra or [])], **kw)
            except RuntimeError as e:
                if "not.ready" in str(e) or "not.processed" in str(e) or "attachment" in str(e).lower():
                    time.sleep(2 + i)
                    continue
                raise
        raise RuntimeError("MAX так и не принял файл (вложение не готово)")

    def send(self, *, chat_id: Any = None, user_id: Any = None, text: str = "", attachments: list | None = None,
             reply_mid: str | None = None) -> dict:
        body: dict[str, Any] = {"text": text}
        if attachments:
            body["attachments"] = attachments
        if reply_mid:
            body["link"] = {"type": "reply", "mid": reply_mid}
        return self.call("POST", "/messages", {"chat_id": chat_id, "user_id": user_id}, body)


# ───────────── менеджеры ↔ MAX ─────────────

def short(name: str) -> str:
    return " ".join((name or "").split()[:2])


WRONG_REPORT = re.compile(r"(не\s*тот|не\s*тому|неверн|неправильн|не\s*правильн|ошибочн|перепутан|не\s*от\s*той).{0,30}рапорт|"
                          r"рапорт.{0,30}(не\s*тот|неверн|неправильн|не\s*правильн|ошибочн|перепутан|не\s*от\s*той)", re.I | re.S)


def report_keyboard(deal_id: str) -> list[dict]:
    """Кнопка под запросом УПД: помощник одним нажатием сообщает, что менеджер приложил не тот рапорт."""
    return [{"type": "inline_keyboard", "payload": {"buttons": [[{"type": "callback", "text": "❌ Рапорт не тот", "payload": f"wrong_report:{deal_id}"}]]}}]


def scan_commands(conn: sqlite3.Connection, mx: "Max", chat_id: str, bot_id: int | None) -> list[dict[str, str]]:
    """Текстовые ответы помощников на запрос УПД вида «не тот рапорт»: команда вернуть сделку на прежний этап. Каждое сообщение один раз."""
    conn.execute("CREATE TABLE IF NOT EXISTS group_commands (mid TEXT PRIMARY KEY, deal_id TEXT, at TEXT)")
    found: list[dict[str, str]] = []
    for m in reversed(mx.call("GET", "/messages", {"chat_id": chat_id, "count": 40}).get("messages") or []):
        if bot_id and (m.get("sender") or {}).get("user_id") == bot_id:
            continue
        link = m.get("link") or {}
        parent = ((link.get("message") or {}).get("mid")) if link.get("type") == "reply" else None
        body = m.get("body") or {}
        mid, text = body.get("mid"), body.get("text") or ""
        if not (parent and mid and text and WRONG_REPORT.search(text)):
            continue
        if one(conn.execute("SELECT 1 FROM group_commands WHERE mid = ?", (mid,))):
            continue
        req = one(conn.execute("SELECT deal_id FROM invoice_requests WHERE max_mid = ? AND kind = 'upd'", (parent,)))
        if not req:
            continue
        conn.execute("INSERT INTO group_commands (mid, deal_id, at) VALUES (?, ?, ?)", (mid, req[0], datetime.now(timezone.utc).isoformat()))
        conn.commit()
        found.append({"deal_id": str(req[0]), "mid": mid, "who": str((m.get("sender") or {}).get("name") or "помощник"), "text": text.strip()[:200]})
    return found


def contact_keyboard() -> list[dict]:
    """Кнопка MAX «поделиться номером»: человек сам отправляет свой контакт, выбрать чужую фамилию нельзя."""
    return [{"type": "inline_keyboard", "payload": {"buttons": [[{"type": "request_contact", "text": "📱 Отправить мой номер"}]]}}]


def phone_of_contact(attachment: dict, sender_id: int) -> tuple[str | None, str]:
    """Номер из вложения-контакта (последние 10 цифр) или (None, причина). Контакт должен быть самого отправителя:
    пересланная чужая карточка не подходит (в `max_info` — пользователь MAX, которому принадлежит номер)."""
    pl = attachment.get("payload") or {}
    info = pl.get("max_info") or {}
    if str(info.get("user_id") or "") != str(sender_id):
        return None, "это не ваш контакт: отправьте свой номер кнопкой ниже"
    digits = re.findall(r"TEL[^:\n]*:([+\d\s()\-]+)", str(pl.get("vcf_info") or "")) or [str(pl.get("phone") or "")]
    for d in digits:
        n = re.sub(r"\D", "", d)[-10:]
        if len(n) == 10:
            return n, ""
    return None, "в контакте нет номера телефона"


def match_managers(conn: sqlite3.Connection, phone10: str) -> list[tuple[str, str]]:
    """Активные менеджеры с этим номером в таблице managers."""
    rows = conn.execute("SELECT vats_login, display_name, phone FROM managers WHERE active = 1 AND is_demo = 0").fetchall()
    return [(r[0], r[1]) for r in rows if re.sub(r"\D", "", str(r[2] or ""))[-10:] == phone10]


def manager_for_user(conn: sqlite3.Connection, synergy_id: str, crm_name: str) -> sqlite3.Row | tuple | None:
    """Менеджер по пользователю CRM. В таблице `managers` бывают одинаковые id у двух людей:
    тогда выбираем по фамилии из CRM."""
    rows = conn.execute("SELECT vats_login, display_name FROM managers WHERE synergy_user = ?", (str(synergy_id),)).fetchall()
    if len(rows) <= 1:
        return rows[0] if rows else None
    surname = {w.lower() for w in re.split(r"\s+", crm_name or "") if w}
    for r in rows:
        if surname & {w.lower() for w in r[1].split()}:
            return r
    return None


def max_id_of(conn: sqlite3.Connection, login: str) -> int | None:
    r = one(conn.execute("SELECT max_user_id FROM manager_max WHERE vats_login = ? ORDER BY at DESC LIMIT 1", (login,)))
    return int(r[0]) if r else None


# ───────────── файлы из группы ─────────────

def file_of(message: dict) -> tuple[str, str, str] | None:
    for a in (message.get("body") or {}).get("attachments") or []:
        if a.get("type") == "file":
            pl = a.get("payload") or {}
            if pl.get("token"):
                return str(pl["token"]), str(a.get("filename") or "счёт"), str(pl.get("url") or "")
    return None


def scan_group(conn: sqlite3.Connection, mx: Max, chat_id: str, bot_id: int | None) -> list[str]:
    """Новые ответы с файлом на наши запросы → строки invoice_files (pending). Возвращает mid новых."""
    new: list[str] = []
    msgs = mx.call("GET", "/messages", {"chat_id": chat_id, "count": 40}).get("messages") or []
    for m in reversed(msgs):
        sender = (m.get("sender") or {}).get("user_id")
        if bot_id and sender == bot_id:
            continue
        link = m.get("link") or {}
        parent = ((link.get("message") or {}).get("mid")) if link.get("type") == "reply" else None
        f = file_of(m)
        mid = (m.get("body") or {}).get("mid")
        if not (parent and f and mid):
            continue
        if one(conn.execute("SELECT 1 FROM invoice_files WHERE file_mid = ?", (mid,))):
            continue
        req = one(conn.execute("SELECT id, deal_id, kind FROM invoice_requests WHERE max_mid = ?", (parent,)))
        if not req:
            continue
        conn.execute("INSERT INTO invoice_files (file_mid, request_id, deal_id, filename, token, status, at, url, kind) "
                     "VALUES (?, ?, ?, ?, ?, 'new', ?, ?, ?)",
                     (mid, req[0], req[1], f[1], f[0], datetime.now(timezone.utc).isoformat(), f[2], req[2] or "invoice"))
        conn.commit()
        new.append(mid)
    return new


def deal_facts(client: Any, deal_id: str) -> dict[str, Any]:
    from app.invoice_request import field, plain
    d = client.get(f"deals/{deal_id}").get("data") or {}
    a = d.get("attributes") or {}
    cu = a.get("customs") or {}
    inns = {re.sub(r"\D", "", field(plain(a.get("description") or ""), "ИНН З") or "")}
    client_name = ""
    try:
        cs = client.get(f"deals/{deal_id}/companies").get("data") or []
        if cs:
            ca = cs[0].get("attributes") or {}
            client_name = str(ca.get("name") or "")
            inns.add(re.sub(r"\D", "", str(ca.get("inn") or "")))
    except Exception:  # noqa: BLE001
        logger.info("компания сделки %s не прочитана", deal_id)
    inns.discard("")
    try:
        expected = float(cu.get("custom-27801") or 0) * float(cu.get("custom-83") or 0) or None
    except (TypeError, ValueError):
        expected = None
    return {"id": deal_id, "number": a.get("number"), "inns": inns, "client": client_name, "expected_total": expected}


def crm_invoices(conn: sqlite3.Connection, client: Any, number: str, date: str, buyer_inn: str = "") -> tuple | None:
    from app.invoice_check import find_invoice
    q = "SELECT id, number, issued, payer_inn, deal_id, amount FROM inv_cache WHERE issued = ?"
    found = find_invoice(conn.execute(q, (date,)).fetchall(), number, date, buyer_inn)
    if found is None:   # счёт только что выставлен: догружаем свежие из CRM и ищем ещё раз
        from app import payments_ui
        payments_ui.sync_invoices(client, conn)
        found = find_invoice(conn.execute(q, (date,)).fetchall(), number, date, buyer_inn)
    return found


def process_upd(conn: sqlite3.Connection, mx: Max, client: Any, chat_id: str, mid: str, deal_id: str, filename: str,
                text: str, facts: dict[str, Any]) -> None:
    """УПД помощника: сверить покупателя со сделкой и записать номер и дату реализации в сделку."""
    from app.invoice_check import parse_upd_text, verify_upd
    parsed = parse_upd_text(text)
    ok, bad, warn = verify_upd(parsed, facts)
    if not ok:
        conn.execute("UPDATE invoice_files SET status = 'rejected', note = ? WHERE file_mid = ?", ("; ".join(bad), mid))
        conn.commit()
        mx.send(chat_id=chat_id, reply_mid=mid,
                text=f"❌ УПД не записан в сделку и менеджеру не отправлен (сделка №{facts['number']}):\n- " + "\n- ".join(bad)
                     + "\nПришлите правильный УПД ответом на запрос.")
        logger.warning("УПД %s по сделке %s отклонён: %s", filename, deal_id, bad)
        return
    client.patch(f"deals/{deal_id}", {"data": {"type": "deals", "id": str(deal_id), "attributes": {"customs": {
        "custom-26749": parsed["number"], "custom-26750": f"{parsed['date']}T00:00:00.000+03:00"}}}})
    conn.execute("UPDATE invoice_files SET status = 'pending', note = ? WHERE file_mid = ?", ("; ".join(warn), mid))
    conn.commit()
    d = parsed["date"]
    text_out = (f"🔗 Реализация № {parsed['number']} от {d[8:10]}.{d[5:7]}.{d[:4]} записана в сделку №{facts['number']} "
                f"(покупатель — {parsed['buyer_name']}).")
    if warn:
        text_out += "\n⚠️ " + "; ".join(warn) + ". Проверьте."
    mx.send(chat_id=chat_id, reply_mid=mid, text=text_out)


def process_new(conn: sqlite3.Connection, mx: Max, client: Any, chat_id: str, settings: Any = None) -> None:
    """Новые файлы: скачать, прочитать, сверить со сделкой; годный счёт привязать к сделке в CRM."""
    import subprocess
    from app.invoice_check import parse_invoice_text, verify
    for mid, deal_id, filename, url, kind, request_id in conn.execute(
            "SELECT file_mid, deal_id, filename, url, kind, request_id FROM invoice_files WHERE status = 'new'").fetchall():
        try:
            if not url:
                raise RuntimeError("MAX не дал ссылку на файл")
            blob = httpx.get(url, timeout=60.0, follow_redirects=True).content
            out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=blob, capture_output=True, timeout=60).stdout
            facts = deal_facts(client, deal_id)
            if kind != "upd" and request_id:   # поля сделки после запроса очищены: сверяем со суммой самого запроса
                try:
                    asked = one(conn.execute("SELECT total FROM invoice_requests WHERE id = ?", (request_id,)))
                except sqlite3.OperationalError:   # колонка появляется при первом запросе счёта после обновления
                    asked = None
                if asked and asked[0]:
                    facts["expected_total"] = float(asked[0])
            if kind == "upd":
                process_upd(conn, mx, client, chat_id, mid, deal_id, filename, out.decode("utf-8", "replace"), facts)
                continue
            parsed = parse_invoice_text(out.decode("utf-8", "replace"))
            inv = crm_invoices(conn, client, parsed["number"], parsed["date"], parsed["buyer_inn"]) if parsed["number"] else None
            ok, bad, warn = verify(parsed, inv, facts)
            if not ok:
                note = "; ".join(bad)
                conn.execute("UPDATE invoice_files SET status = 'rejected', note = ? WHERE file_mid = ?", (note, mid))
                conn.commit()
                mx.send(chat_id=chat_id, reply_mid=mid,
                        text=f"❌ Счёт не привязан и менеджеру не отправлен (сделка №{facts['number']}):\n- " + "\n- ".join(bad)
                             + "\nПришлите правильный счёт ответом на запрос.")
                logger.warning("счёт %s по сделке %s отклонён: %s", filename, deal_id, note)
                continue
            if not inv[4]:
                client.patch(f"invoices/{inv[0]}", {"data": {"type": "invoices", "id": str(inv[0]),
                             "relationships": {"deal": {"data": {"type": "deals", "id": str(deal_id)}}}}})
                conn.execute("UPDATE inv_cache SET deal_id = ?, deal_number = ? WHERE id = ?", (str(deal_id), facts["number"], inv[0]))
            conn.execute("UPDATE invoice_files SET status = 'pending', inv_id = ?, note = ? WHERE file_mid = ?",
                         (inv[0], "; ".join(warn), mid))
            conn.commit()
            text = f"🔗 Счёт {inv[1]} привязан к сделке №{facts['number']} в CRM (покупатель — {parsed['buyer_name']})."
            if settings is not None and getattr(settings, "period_status", False):
                from app import period_close
                text += "\n" + period_close.mark_invoiced(client, deal_id) + "."
            if warn:
                text += "\n⚠️ " + "; ".join(warn) + ". Проверьте."
            mx.send(chat_id=chat_id, reply_mid=mid, text=text)
        except Exception as e:  # noqa: BLE001 — не знаем, привязали ли: не повторяем вслепую, сообщаем
            logger.exception("проверка счёта %s не удалась", mid)
            conn.execute("UPDATE invoice_files SET status = 'failed', error = ? WHERE file_mid = ?", (str(e)[:500], mid))
            conn.commit()
            try:
                mx.send(chat_id=chat_id, reply_mid=mid, text=f"⚠️ Не смог проверить счёт ({str(e)[:120]}). Менеджеру не отправлен, проверьте вручную.")
            except Exception:  # noqa: BLE001
                pass


def deliver_pending(conn: sqlite3.Connection, mx: Max, client: Any, chat_id: str, only_login: str | None = None) -> None:
    rows = conn.execute("SELECT file_mid, deal_id, filename, token, manager_login, kind FROM invoice_files "
                        "WHERE status = 'pending'").fetchall()
    for mid, deal_id, filename, token, login, kind in rows:
        try:
            if not login:
                d = client.get(f"deals/{deal_id}", include="responsible").get("data") or {}
                uid = (((d.get("relationships") or {}).get("responsible") or {}).get("data") or {}).get("id")
                u = (client.get(f"users/{uid}").get("data") or {}).get("attributes") or {} if uid else {}
                crm_name = " ".join(x for x in (u.get("first-name"), u.get("last-name")) if x)
                mgr = manager_for_user(conn, str(uid), crm_name) if uid else None
                if not mgr:
                    _fail(conn, mx, chat_id, mid, "не определил менеджера по сделке — перешлите счёт вручную")
                    continue
                login = mgr[0]
                conn.execute("UPDATE invoice_files SET manager_login = ? WHERE file_mid = ?", (login, mid))
                conn.commit()
            if only_login and login != only_login:
                continue
            uid_max = max_id_of(conn, login)
            name = (one(conn.execute("SELECT display_name FROM managers WHERE vats_login = ?", (login,))) or [login])[0]
            if uid_max is None:
                if not one(conn.execute("SELECT 1 FROM max_state WHERE key = ?", (f"warned:{mid}",))):
                    mx.send(chat_id=chat_id, reply_mid=mid,
                            text=f"⏳ {short(name)} ещё не подключил бота: пусть откроет личный чат с «Techno-res», "
                                 f"нажмёт «Старт» и отправит свой номер телефона. Счёт отправится сам.")
                    conn.execute("INSERT OR REPLACE INTO max_state (key, value) VALUES (?, '1')", (f"warned:{mid}",))
                    conn.commit()
                continue
            mx.send(user_id=uid_max, text=f"{'📄 УПД' if kind == 'upd' else '🧾 Счёт'} по сделке {deal_url(deal_id)}\n{filename}",
                    attachments=[{"type": "file", "payload": {"token": token}}])
            conn.execute("UPDATE invoice_files SET status = 'sent' WHERE file_mid = ?", (mid,))
            conn.commit()
            mx.send(chat_id=chat_id, reply_mid=mid, text=f"✅ {'УПД' if kind == 'upd' else 'Счёт'} отправлен менеджеру: {short(name)}")
            logger.info("счёт %s по сделке %s отправлен менеджеру %s", filename, deal_id, login)
        except Exception as e:  # noqa: BLE001
            logger.warning("доставка счёта %s не удалась: %s", mid, e)
            conn.execute("UPDATE invoice_files SET status = 'failed', error = ? WHERE file_mid = ?", (str(e)[:500], mid))
            conn.commit()


def deal_url(deal_id: str) -> str:
    from app.invoice_request import DEAL_URL
    return DEAL_URL.format(deal_id)


def _fail(conn: sqlite3.Connection, mx: Max, chat_id: str, mid: str, why: str) -> None:
    conn.execute("UPDATE invoice_files SET status = 'failed', error = ? WHERE file_mid = ?", (why, mid))
    conn.commit()
    try:
        mx.send(chat_id=chat_id, reply_mid=mid, text=f"⚠️ {why}")
    except Exception:  # noqa: BLE001
        logger.exception("не смог сообщить в группу об ошибке доставки")


# ───────────── личный чат с ботом: регистрация менеджера ─────────────

def handle_update(conn: sqlite3.Connection, mx: Max, client: Any, chat_id: str, upd: dict, settings: Any = None) -> None:
    kind = upd.get("update_type")
    if kind == "bot_started":
        uid = (upd.get("user") or {}).get("user_id")
        if uid:
            prompt(conn, mx, int(uid))
    elif kind == "message_created":
        m = upd.get("message") or {}
        rec = m.get("recipient") or {}
        sender = m.get("sender") or {}
        if rec.get("chat_type") != "dialog" or sender.get("is_bot") or not sender.get("user_id"):
            return
        uid = int(sender["user_id"])
        contact = next((a for a in (m.get("body") or {}).get("attachments") or [] if a.get("type") == "contact"), None)
        if contact is None:
            prompt(conn, mx, uid)
            return
        phone, why = phone_of_contact(contact, uid)
        if phone is None:
            mx.send(user_id=uid, text=f"❌ {why}.", attachments=contact_keyboard())
            return
        found = match_managers(conn, phone)
        if len(found) != 1:
            mx.send(user_id=uid, text="❌ По этому номеру я не могу однозначно определить сотрудника"
                    + (" — номер записан у нескольких." if found else " — его нет в списке менеджеров.")
                    + " Напишите руководителю, он поправит данные.")
            logger.warning("подключение MAX %s: номер ...%s подошёл %s сотрудникам", uid, phone[-4:], len(found))
            return
        login, name = found[0]
        conn.execute("DELETE FROM manager_max WHERE vats_login = ? OR max_user_id = ?", (login, uid))   # один человек — один аккаунт
        conn.execute("INSERT INTO manager_max (max_user_id, vats_login, name, at) VALUES (?, ?, ?, ?)",
                     (uid, login, name, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        mx.send(user_id=uid, text=f"✅ Вы подключены как {short(name)}. Счета по вашим сделкам будут приходить сюда.")
        logger.info("менеджер %s подключил MAX %s по номеру", login, uid)
        deliver_pending(conn, mx, client, chat_id, only_login=login)
    elif kind == "message_callback":
        cb = upd.get("callback") or {}
        payload = str(cb.get("payload") or "")
        if payload.startswith("wrong_report:") and settings is not None:
            from app import period_close
            who = str((cb.get("user") or {}).get("name") or "помощник")
            answer = period_close.helper_rejected(conn, settings, client, payload.split(":", 1)[1], who, "помощник нажал «Рапорт не тот»")
            try:
                mx.call("POST", "/answers", {"callback_id": cb.get("callback_id")}, {"notification": "Принято"})
            except Exception:  # noqa: BLE001
                logger.exception("не смог ответить на нажатие кнопки")
            mx.send(chat_id=chat_id, text=answer)
            return
        if payload.startswith("reg:"):   # старые кнопки со списком фамилий больше не подключают
            try:
                mx.call("POST", "/answers", {"callback_id": cb.get("callback_id")},
                        {"notification": "Подключение теперь по номеру телефона: напишите боту любое слово"})
            except Exception:  # noqa: BLE001
                logger.exception("не смог ответить на старую кнопку")


def prompt(conn: sqlite3.Connection, mx: Max, uid: int) -> None:
    r = one(conn.execute("SELECT name FROM manager_max WHERE max_user_id = ?", (uid,)))
    if r:
        mx.send(user_id=uid, text=f"✅ Вы уже подключены как {short(r[0])}. Счета по вашим сделкам приходят сюда.")
    else:
        mx.send(user_id=uid, text="Здравствуйте! Чтобы получать счета по своим сделкам, нажмите кнопку и отправьте свой номер "
                                  "телефона: я сверю его со списком сотрудников.", attachments=contact_keyboard())


def loop(settings: Any, make_client: Any, connect_db: Any) -> None:
    """Фоновый поток: история группы (файлы) + обновления бота (регистрация менеджеров)."""
    conn = connect_db(settings.db_path)
    conn.execute("PRAGMA busy_timeout = 60000")   # базу делят несколько фоновых потоков дашборда
    conn.executescript(SCHEMA)
    for col in ("url TEXT", "inv_id TEXT", "note TEXT", "kind TEXT NOT NULL DEFAULT 'invoice'"):
        try:
            conn.execute(f"ALTER TABLE invoice_files ADD COLUMN {col}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    conn.commit()
    mx = Max(settings.max_token, settings.max_api)
    chat_id = settings.invoice_chat_id
    bot_id = None
    try:
        bot_id = int(mx.call("GET", "/me").get("user_id"))
    except Exception:  # noqa: BLE001
        logger.warning("не получил свой user_id у MAX")
    last_group = 0.0
    while True:
        try:
            conn.commit()      # конец прежней транзакции: иначе соединение держит старый снимок WAL и запись маркера падает «database is locked» (04.12.2026: ~3 раза в минуту, журнал записи 1,2 ГБ)
            m = one(conn.execute("SELECT value FROM max_state WHERE key = 'marker'"))
            params = {"timeout": 8, "types": "bot_started,message_callback,message_created"}
            if m:
                params["marker"] = int(m[0])
            data = mx.call("GET", "/updates", params)
            client = make_client(settings)
            for upd in data.get("updates") or []:
                try:
                    handle_update(conn, mx, client, chat_id, upd, settings)
                except Exception:  # noqa: BLE001
                    logger.exception("обновление MAX не обработано")
            if data.get("marker") is not None:
                conn.execute("INSERT OR REPLACE INTO max_state (key, value) VALUES ('marker', ?)", (str(data["marker"]),))
                conn.commit()
            if time.time() - last_group >= GROUP_POLL_SEC:
                last_group = time.time()
                scan_group(conn, mx, chat_id, bot_id)
                for cmd in scan_commands(conn, mx, chat_id, bot_id):
                    from app import period_close
                    mx.send(chat_id=chat_id, reply_mid=cmd["mid"], text=period_close.helper_rejected(conn, settings, client, cmd["deal_id"], cmd["who"], f"помощник написал: «{cmd['text']}»"))
                process_new(conn, mx, client, chat_id, settings)
                deliver_pending(conn, mx, client, chat_id)
        except Exception:  # noqa: BLE001
            logger.exception("опрос MAX не удался")
            time.sleep(10)
