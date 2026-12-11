"""Запрос счёта: кнопка «Запросить Счет» в сделке → сообщение помощникам в группе MAX.

Почему так (25.11.2026): письма из CRM ходят нестабильно, а помощнику нужно узнать о запросе сразу.
Сценарий CRM кроме письма вызывает вебхук `POST /api/synergy-invoice-request-hook/<секрет>`; мы берём из тела
только номер сделки, остальное перечитываем из CRM (телу чужого вебхука не верим), пишем запрос в свою таблицу
и отправляем сообщение в группу MAX «Счета менеджеров».

Повтор: нажали дважды за `DEDUP_MIN` минут — второе сообщение не шлём (в базе остаётся то же обращение).
Создание сообщения не повторяем вслепую: таймаут — это «неизвестно», запись в базе сделана до отправки,
статус `sent` ставится только после успешного ответа MAX.
"""
from __future__ import annotations

import html
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.deal_company_sync import extract_deal_id

logger = logging.getLogger("invoice_request")


def one(cur: Any) -> Any:
    """Одна строка запроса. Курсор закрываем сразу: незакрытый после fetchone() держит старый снимок базы (WAL),
    и следующая запись этого соединения падает мгновенно с «database is locked», не дожидаясь таймаута."""
    row = cur.fetchone()
    cur.close()
    return row

DEAL_URL = "https://app.synergycrm.ru/deals/{}"
DEDUP_MIN = 10
CA_BUNDLE = Path(os.environ.get("DASH_MAX_CA", "/home/claude/max/app/certs/russian_trusted.pem"))   # корневой сертификат Минцифры для API MAX
SCHEMA = """
CREATE TABLE IF NOT EXISTS invoice_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,            -- new | sent | failed | dry
    text TEXT,
    max_mid TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoice_requests_deal ON invoice_requests(deal_id, created_at);
"""


def plain(text: str) -> str:
    """Описание сделки приходит с <br>: переводим в строки."""
    t = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    lines = [html.unescape(x).strip() for x in t.splitlines()]
    return "\n".join(x for x in lines if x and not re.fullmatch(r"[^:]+:\s*(-|0 ₽)?", x))


def clean_name(x: str) -> str:
    return re.sub(r"(\s*-\s*)+$", "", re.sub(r"[\s\xa0]+", " ", x or "")).strip(" -")


def transport_name(tr: dict[str, Any], types: dict[str, Any] | None = None) -> str:
    """Название техники: сначала «brand» карточки, потом custom-30419 (там бывают одни прочерки), потом тип транспорта."""
    ta = tr.get("attributes") or {}
    for raw in (ta.get("brand"), (ta.get("customs") or {}).get("custom-30419")):
        n = clean_name(str(raw or ""))
        if n:
            return n
    tid = (((tr.get("relationships") or {}).get("transport-type") or {}).get("data") or {}).get("id")
    return clean_name(str((types or {}).get(tid) or ""))


def field(body: str, name: str) -> str:
    """Значение строки «Название: значение» из описания сделки (его собирает сама CRM)."""
    m = re.search(rf"^{re.escape(name)}:\s*(.+)$", body, flags=re.M)
    return m.group(1).strip() if m else ""


def _ru_date(v: Any) -> str:
    """«2026-11-30T00:00:00.000+03:00» → «30.11.2026»; уже готовую строку оставляем как есть."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(v or ""))
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}" if m else str(v or "").strip()


def deal_or_text(deal_value: Any, body: str, name: str) -> str:
    """Поле сделки важнее описания: описание CRM — снимок заявки на момент создания сделки (11.12.2026 в сделке №66844 там осталось «Начало работ: 16.07.2026» от старой заявки,
    а настоящая дата — 30.11.2026 в поле сделки). Если поле сделки пусто, берём строку из описания."""
    v = str(deal_value or "").strip()
    return v or field(body, name)


def rate_warning(price: Any, rate: Any) -> str:
    """Сумма запроса = количество × «Ставка З» (решение владельца 26.11.2026), а клиенту менеджер называет «Ц наша» (из заявки). Если числа разные, счёт уйдёт на «Ставку З» —
    11.12.2026 по сделке №66997 пришёл запрос на 24 000 вместо 26 000: «Ц наша» 3 250, а «Ставка З» в сделке осталась 3 000. Не молчим: пишем предупреждение."""
    try:
        p, r = float(str(price).replace(" ", "").replace(",", ".")), float(rate)
    except (TypeError, ValueError):
        return ""
    if abs(p - r) < 0.005:
        return ""
    f = lambda v: f"{v:,.2f}".replace(",", " ").rstrip("0").rstrip(".").replace(".", ",")
    return f"⚠️ «Ставка З» в сделке {f(r)} ₽ не совпадает с «Ц наша» {f(p)} ₽: сумма посчитана по Ставке З — сверьте цену с менеджером до выставления."


def person(attrs: dict[str, Any]) -> str:
    return " ".join(x for x in (attrs.get("first-name"), attrs.get("last-name")) if x) or str(attrs.get("name") or "")


def build_text(deal: dict[str, Any], managers: list[str], deal_id: str, company: str = "", company_inn: str = "",
               transports: list[str] | None = None, extra_lines: list[str] | None = None) -> str:
    """Формат утверждён владельцем 25.11.2026."""
    a = deal.get("attributes") or {}
    body = plain(a.get("description") or "")
    inn = company_inn or field(body, "ИНН З")      # ИНН компании сделки важнее описания (снимок старой заявки: 11.12.2026 в 4 из 32 запросов ИНН не совпадал с названием)
    client = (company or "Клиент не указан") + (f" ИНН : {inn}" if inn else "")
    price = field(body, "Ц наша") or str((a.get("customs") or {}).get("custom-83") or "")
    customs = a.get("customs") or {}
    qty = customs.get("custom-27801")
    try:
        qty = f"{float(qty):g}"
    except (TypeError, ValueError):
        qty = str(qty or "")
    unit = customs.get("custom-27802")
    unit = unit[0] if isinstance(unit, list) and unit else (unit or "")
    main = deal_sum(deal)
    trips, trip_price, d_sum, d_why = delivery_sum(deal)
    if main is None:
        total_lines = ["", "💰 Сумма счёта: не указана (нет количества или «Ставка З»)"]
    elif trips:
        total_lines = ["", f"💰 ИТОГО к счёту: {money(main + d_sum)}",
                       f"   услуга {money(main)} + доставка {money(d_sum)} (рейсов {trips} × {money(trip_price)})"]
    else:
        total_lines = ["", f"💰 ИТОГО к счёту: {money(main)}"] + ([f"   ⚠️ доставка не учтена: {d_why}"] if d_why else [])
    org = customs.get("custom-84")          # «Юр лицо З» — от какой нашей организации выставлять счёт (07.12.2026, просьба владельца)
    org = (org[0] if isinstance(org, (list, tuple)) and org else (org or ""))
    org = str(org).strip()
    lines = [f"🧾 Запрос счёта по сделке №{a.get('number') or deal_id}",
             f"Клиент: {client}",
             f"Выставить счёт от: {org}" if org else "⚠️ Выставить счёт от: Юр лицо З в сделке не указано — уточните у менеджера",
             "Транспорт: " + ("; ".join(transports) if transports else "не указан"),
             f"Начало работ: {_ru_date(customs.get('custom-11912')) or field(body, 'Начало работ')}",
             f"Адрес объекта: {deal_or_text(customs.get('custom-77'), body, 'Адрес объекта')}",
             f"Ц наша: {price}",
             f"Кол-во ед: {qty}",
             f"Ед: {unit}",
             *([f"Сумма за услугу: {money(main)}"] if main is not None else []),
             DEAL_URL.format(deal_id),
             "Менеджер(ы): " + (", ".join(managers) if managers else "не указан"),
             *(extra_lines or []),
             *([w] if (w := rate_warning(field(body, "Ц наша"), customs.get("custom-83"))) else []),
             *total_lines]
    return "\n".join(lines)


def pick_company(companies: list[dict[str, Any]], inn: str) -> dict[str, Any] | None:
    """Компания контакта, которой заменяем контакт в сделке: с тем же ИНН; если ИНН не совпал ни у одной,
    но компания у контакта одна — она; иначе не угадываем."""
    digits = re.sub(r"\D", "", inn or "")
    for c in companies:
        if digits and re.sub(r"\D", "", str((c.get("attributes") or {}).get("inn") or "")) == digits:
            return c
    return companies[0] if len(companies) == 1 else None


def normalize_client(client: Any, deal: dict[str, Any], deal_id: str, inn: str, write: bool) -> str:
    """Правило владельца 25.11.2026: если «Клиент» сделки — контакт, ИНН указан и у контакта есть компания,
    ставим в сделку компанию вместо контакта. Возвращает описание действия (для журнала).

    Без ИНН, без компании у контакта или если компания в сделке уже стоит — ничего не трогаем.
    `write=False` — сухой режим: только сообщаем, что сделали бы."""
    rels = deal.get("relationships") or {}
    contact = ((rels.get("contact") or {}).get("data") or {}).get("id")
    company = ((rels.get("company") or {}).get("data") or {}).get("id")
    if not contact or company:
        return "клиент уже компания или не задан — не трогаем"
    if not re.sub(r"\D", "", inn or ""):
        return "ИНН З не указан — не трогаем"
    comps = client.get(f"contacts/{contact}/companies").get("data") or []
    chosen = pick_company(comps, inn)
    if chosen is None:
        return f"у контакта {contact} {'нет компании' if not comps else 'несколько компаний, ИНН не совпал'} — не трогаем"
    name = (chosen.get("attributes") or {}).get("name")
    if not write:
        return f"[сухой режим] заменили бы контакт {contact} на компанию {chosen['id']} «{name}»"
    client.patch(f"deals/{deal_id}/relationships/company", {"data": {"type": "companies", "id": str(chosen["id"])}})
    client.patch(f"deals/{deal_id}/relationships/contact", {"data": None})
    return f"контакт {contact} заменён на компанию {chosen['id']} «{name}»"


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=60)
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE invoice_requests ADD COLUMN kind TEXT NOT NULL DEFAULT 'invoice'")  # invoice | upd
        conn.commit()
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):
            raise
    try:
        conn.execute("ALTER TABLE invoice_requests ADD COLUMN total REAL")   # сумма запроса: по ней потом сверяем присланный счёт
        conn.commit()
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):
            raise
    return conn


def recent_duplicate(conn: sqlite3.Connection, deal_id: str, kind: str = "invoice", text: str | None = None,
                     minutes: float = DEDUP_MIN) -> bool:
    """Такой же запрос уже был недавно. Без `text` — любой запрос по сделке (двойной вебхук за секунды); с `text` —
    только тот же самый текст: изменили сделку и нажали снова — это новый запрос, его нельзя глотать."""
    since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    sql = "SELECT 1 FROM invoice_requests WHERE deal_id = ? AND kind = ? AND created_at >= ? AND status IN ('sent','dry','new')"
    args: list = [deal_id, kind, since]
    if text is not None:
        sql += " AND text = ?"
        args.append(text)
    return one(conn.execute(sql, args)) is not None


def send_max(token: str, api: str, chat_id: str, text: str) -> str:
    verify: str | bool = str(CA_BUNDLE) if CA_BUNDLE.exists() else True
    r = httpx.post(f"{api.rstrip('/')}/messages", params={"chat_id": chat_id}, json={"text": text},
                   headers={"Authorization": token}, timeout=20.0, verify=verify)
    data = r.json()
    if r.status_code >= 400:
        raise RuntimeError(f"MAX HTTP {r.status_code}: {data}")
    return str(((data.get("message") or {}).get("body") or {}).get("mid") or "")


def money(value: float) -> str:
    """70000 → «70 000 ₽», 70000.5 → «70 000,50 ₽»."""
    txt = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return (txt[:-3] if txt.endswith(",00") else txt) + " ₽"


def deal_sum(deal: dict[str, Any]) -> float | None:
    """Сумма запроса: «Кол-во ед» × «Ставка З» (так решил владелец 26.11.2026). Нет любого из чисел — None."""
    cu = (deal.get("attributes") or {}).get("customs") or {}
    try:
        qty, rate = float(cu.get("custom-27801")), float(cu.get("custom-83"))
    except (TypeError, ValueError):
        return None
    return qty * rate


def delivery_sum(deal: dict[str, Any]) -> tuple[int, float, float, str]:
    """(рейсов, цена рейса, сумма доставки, причина). Доставка есть, если менеджер выбрал «чем везем?» и указал рейсы и цену;
    выбрал, но не дозаполнил — сумма 0 и причина, чтобы менеджеру сказали, что доставка в сумму не вошла."""
    from app import freight_deals
    trips, price, _kind, why = freight_deals.freight_plan((deal.get("attributes") or {}).get("customs") or {})
    if trips:
        return trips, float(price or 0), trips * float(price or 0), ""
    return 0, 0.0, 0.0, why


def confirm_text(company: str, transports: list[str], total: float | None, delivery: tuple[int, float, float, str] | None = None) -> str:
    """Сумма = «Кол-во ед × Ставка З» + «Кол-во рейсов × Цена рейса» (решение владельца 26.11.2026)."""
    what = ", ".join(transports) if transports else "транспорт не указан"
    trips, price, d_sum, why = delivery or (0, 0.0, 0.0, "")
    if total is None:
        price_txt = "(сумма не указана: нет количества или «Ставка З»)"
    elif trips:
        price_txt = f"на сумму {money(total + d_sum)} (техника {money(total)} + доставка {money(d_sum)}: рейсов {trips} × {money(price)})"
    else:
        price_txt = f"на сумму {money(total)}" + (f" (доставка в сумму не вошла: {why})" if why else "")
    return f"Заявка на оформление счёта для «{company or 'клиент не указан'}» за «{what}» {price_txt} отправлена."


def send_to_manager(conn: sqlite3.Connection, s: Any, client: Any, deal: dict[str, Any], text: str) -> bool:
    """Личное сообщение ответственному по сделке менеджеру. Не подключил бота MAX — молча False (бот не может писать первым)."""
    from app.invoice_max import Max, manager_for_user, max_id_of
    uid = (((deal.get("relationships") or {}).get("responsible") or {}).get("data") or {}).get("id")
    if not uid:
        return False
    attrs = (client.get(f"users/{uid}").get("data") or {}).get("attributes") or {}
    mgr = manager_for_user(conn, str(uid), person(attrs))
    mid = max_id_of(conn, mgr[0]) if mgr else None
    if mid is None:
        return False
    Max(s.max_token, s.max_api).send(user_id=mid, text=text)
    return True


def confirm_to_manager(conn: sqlite3.Connection, s: Any, client: Any, deal: dict[str, Any], deal_id: str, company: str,
                       transports: list[str]) -> None:
    """Личное сообщение ответственному менеджеру: его запрос ушёл помощникам. Не получилось (менеджер ещё не подключил
    бота, MAX не ответил) — запрос от этого не страдает, только пишем в журнал."""
    try:
        from app.invoice_max import Max, manager_for_user, max_id_of
        uid = (((deal.get("relationships") or {}).get("responsible") or {}).get("data") or {}).get("id")
        if not uid:
            logger.info("подтверждение менеджеру по сделке %s: ответственный не указан", deal_id)
            return
        attrs = (client.get(f"users/{uid}").get("data") or {}).get("attributes") or {}
        mgr = manager_for_user(conn, str(uid), person(attrs))
        mid = max_id_of(conn, mgr[0]) if mgr else None
        if mid is None:
            logger.info("подтверждение менеджеру по сделке %s: %s не подключил бота MAX", deal_id, mgr[0] if mgr else "менеджер не найден")
            return
        Max(s.max_token, s.max_api).send(user_id=mid, text=confirm_text(company, transports, deal_sum(deal), delivery_sum(deal)))
        logger.info("подтверждение менеджеру %s по сделке %s отправлено", mgr[0], deal_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("подтверждение менеджеру по сделке %s не отправлено: %s", deal_id, e)


FIELD_INVOICE_SUM = "custom-30816"   # «сумма счета» в сделке: сюда пишем сумму запроса, помощник по ней находит и привязывает счёт (09.12.2026)

CLEAR_FIELDS = {"custom-27801": "Кол-во ед", "custom-27802": "Ед", "custom-30793": "Чем везем",
                "custom-30796": "Кол-во рейсов", "custom-30795": "Цена рейса"}


def write_invoice_sum(client: Any, deal_id: str, total: float | None) -> bool:
    """Записать в сделку сумму запроса (поле «сумма счета»). Сбой запрос не ломает: помощник просто не увидит подсказку."""
    if total is None:
        return False
    try:
        client.patch(f"deals/{deal_id}", {"data": {"type": "deals", "id": str(deal_id), "attributes": {"customs": {FIELD_INVOICE_SUM: round(float(total), 2)}}}})
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("запрос счёта: сумму %s в сделку %s не записали: %s", total, deal_id, str(e)[:150])
        return False


def _empty(v: Any) -> bool:
    return v in (None, "", [], [""], [None])


def clear_request_fields(client: Any, deal_id: str) -> list[str]:
    """Очистить поля запроса в сделке. Возвращает названия полей, которые очистить НЕ удалось (пусто — всё чисто).

    Числа очищаются значением null, а списки Synergy иногда принимает только как пустой список: пробуем по очереди
    null, [] и пустую строку и после каждой попытки перечитываем сделку (верим только прочитанному)."""
    left = list(CLEAR_FIELDS)
    for empty in (None, [], ""):
        try:
            client.patch(f"deals/{deal_id}", {"data": {"type": "deals", "id": str(deal_id),
                                                       "attributes": {"customs": {k: empty for k in left}}}})
        except Exception as e:  # noqa: BLE001
            logger.info("очистка полей сделки %s значением %r не прошла: %s", deal_id, empty, str(e)[:100])
        try:
            customs = ((client.get(f"deals/{deal_id}").get("data") or {}).get("attributes") or {}).get("customs") or {}
        except Exception as e:  # noqa: BLE001
            logger.warning("после очистки сделку %s не прочитать: %s", deal_id, e)
            return [CLEAR_FIELDS[k] for k in left]
        left = [k for k in left if not _empty(customs.get(k))]
        if not left:
            return []
    return [CLEAR_FIELDS[k] for k in left]


def request_is_empty(deal: dict[str, Any]) -> bool:
    """В сделке нечего запрашивать: нет ни количества единиц, ни доставки (поля уже очищены прошлым запросом или не заполнены)."""
    cu = (deal.get("attributes") or {}).get("customs") or {}
    return _empty(cu.get("custom-27801")) and delivery_sum(deal)[0] == 0 and _empty(cu.get("custom-30793"))


WEBHOOK_TTL = 180   # замок вебхука старше этого считаем брошенным (процесс упал)


def claim_webhook(conn: sqlite3.Connection, kind: str, deal_id: str, ttl: float = WEBHOOK_TTL) -> bool:
    """Занять обработку вебхука по сделке. CRM иногда зовёт вебхук дважды за секунды: пока первый создаёт сделки на
    перевозку и пишет помощникам, второй должен уйти, а не создать дубли. Замок в базе: держит и при нескольких процессах."""
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS webhook_busy (kind TEXT NOT NULL, deal_id TEXT NOT NULL, ts REAL NOT NULL, PRIMARY KEY (kind, deal_id))")
        conn.execute("DELETE FROM webhook_busy WHERE ts < ?", (time.time() - ttl,))
        conn.execute("INSERT INTO webhook_busy (kind, deal_id, ts) VALUES (?, ?, ?)", (kind, str(deal_id), time.time()))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def release_webhook(conn: sqlite3.Connection, kind: str, deal_id: str) -> None:
    try:
        conn.execute("DELETE FROM webhook_busy WHERE kind = ? AND deal_id = ?", (kind, str(deal_id)))
        conn.commit()
    except sqlite3.Error:
        logger.exception("не снял замок вебхука %s %s", kind, deal_id)


def handle_webhook_sync(payload: dict) -> None:
    from app.config import get_settings

    deal_id = extract_deal_id(payload)
    if not deal_id:
        logger.warning("запрос счёта: в теле нет номера сделки: %.300s", payload)
        return
    s = get_settings()
    conn = connect(s.db_path)
    if not claim_webhook(conn, "invoice", deal_id):
        logger.info("запрос счёта: сделка %s уже обрабатывается — второй вызов вебхука пропущен", deal_id)
        return
    try:
        _handle_locked(deal_id, s, conn)
    finally:
        release_webhook(conn, "invoice", deal_id)


def deal_transports(client: Any, deal_id: str) -> list[str]:
    """Названия техники для запроса: карточки транспорта сделки, а если их нет — «Тип транспорта» самой сделки (08.12.2026)."""
    transports: list[str] = []
    try:
        trs = client.get(f"deals/{deal_id}/transports", include="transport-type")
        types = {i["id"]: (i.get("attributes") or {}).get("name") for i in trs.get("included") or []
                 if i.get("type") == "transport-types"}
        for tr in trs.get("data") or []:
            n = transport_name(tr, types)
            if n:
                transports.append(n)
    except Exception as e:  # noqa: BLE001
        logger.info("запрос счёта: транспорт сделки %s не прочитать (%s)", deal_id, e)
    if not transports:   # карточек техники в сделке нет — берём «Тип транспорта» самой сделки (08.12.2026: писали «не указан» при заполненном типе)
        try:
            r = client.get(f"deals/{deal_id}", include="transport-type")
            tid = ((((r.get("data") or {}).get("relationships") or {}).get("transport-type") or {}).get("data") or {}).get("id")
            n = clean_name(str(next((i["attributes"].get("name") for i in r.get("included") or []
                                    if i.get("type") == "transport-types" and i.get("id") == tid), "") or ""))
            if n:
                transports.append(n)
        except Exception as e:  # noqa: BLE001
            logger.info("запрос счёта: тип транспорта сделки %s не прочитать (%s)", deal_id, e)
    return transports


def _handle_locked(deal_id: str, s: Any, conn: sqlite3.Connection) -> None:
    from app.collector import SynergyClient

    if recent_duplicate(conn, deal_id, minutes=5 / 60):   # двойной вебхук подряд; поправил сделку и нажал снова — уже новый запрос
        logger.info("запрос счёта: сделка %s только что запрошена — повтор не шлём", deal_id)
        return
    client = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                           min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)
    try:
        deal = client.get(f"deals/{deal_id}", include="responsible,contact,company,source").get("data") or {}
    except Exception as e:  # noqa: BLE001 - фоновая задача обязана дожить до лога
        logger.warning("запрос счёта: сделку %s не прочитать (%s)", deal_id, e)
        deal = {}
    managers: list[str] = []

    def add_user(uid: Any) -> None:
        try:
            n = person((client.get(f"users/{uid}").get("data") or {}).get("attributes") or {})
            if n and n not in managers:
                managers.append(n)
        except Exception as e:  # noqa: BLE001
            logger.info("запрос счёта: сотрудник %s не прочитан (%s)", uid, e)

    resp = (((deal.get("relationships") or {}).get("responsible") or {}).get("data") or {}).get("id")
    if resp:
        add_user(resp)
    try:
        for p in client.get(f"deals/{deal_id}/performers").get("data") or []:
            if p.get("type") == "users":
                add_user(p.get("id"))
            else:
                n = person(p.get("attributes") or {})
                if n and n not in managers:
                    managers.append(n)
    except Exception as e:  # noqa: BLE001
        logger.info("запрос счёта: соисполнителей сделки %s не прочитать (%s)", deal_id, e)
    company = inn = ""
    try:
        cs = client.get(f"deals/{deal_id}/companies").get("data") or []
        if cs:
            ca = cs[0].get("attributes") or {}
            company, inn = str(ca.get("name") or "").strip(), str(ca.get("inn") or "").strip()
    except Exception as e:  # noqa: BLE001
        logger.info("запрос счёта: компанию сделки %s не прочитать (%s)", deal_id, e)
    try:
        body_inn = field(plain((deal.get("attributes") or {}).get("description") or ""), "ИНН З")
        logger.info("запрос счёта: сделка %s: %s", deal_id,
                    normalize_client(client, deal, deal_id, body_inn or inn, bool(s.invoice_fix_client)))
    except Exception as e:  # noqa: BLE001
        logger.warning("запрос счёта: сделка %s: замена контакта на компанию не удалась (%s)", deal_id, e)
    transports = deal_transports(client, deal_id)
    extra: list[str] = []
    try:
        from app import freight_deals
        made, note = freight_deals.ensure_deals(conn, client, deal, deal_id, DEAL_URL.format(deal_id),
                                                create=bool(s.invoice_freight_create))
        trips, _price, _kind, _why = freight_deals.freight_plan((deal.get("attributes") or {}).get("customs") or {})
        if trips:
            ok, problems = freight_deals.verify_created(conn, client, deal, deal_id) if s.invoice_freight_create else (False, ["создание сделок выключено"])
            if not ok or note:
                msg = (f"⚠️ Запрос счёта по сделке №{(deal.get('attributes') or {}).get('number') or deal_id} НЕ отправлен: "
                       f"сделки на перевозку не подтверждены — " + "; ".join(problems + ([note] if note else [])) +
                       f". Менеджер: {', '.join(managers) or 'не указан'}. Исправьте и нажмите кнопку ещё раз.")
                conn.execute("INSERT INTO invoice_requests (deal_id, created_at, status, text, kind, error) VALUES (?, ?, 'blocked', ?, 'invoice', ?)",
                             (deal_id, datetime.now(timezone.utc).isoformat(), msg, msg))
                conn.commit()
                if s.invoice_max_send and s.max_token and s.invoice_chat_id:
                    send_max(s.max_token, s.max_api, s.invoice_chat_id, msg)
                logger.warning("запрос счёта: сделка %s заблокирована: %s", deal_id, msg)
                return
        extra = freight_deals.delivery_block(deal, made)
    except Exception as e:  # noqa: BLE001 — не знаем, что с перевозкой: счёт не отправляем, зовём человека
        logger.warning("запрос счёта: сделки на перевозку по %s: %s", deal_id, e)
        msg = f"⚠️ Запрос счёта по сделке {deal_id} не отправлен: ошибка при создании сделок на перевозку ({str(e)[:100]})."
        if s.invoice_max_send and s.max_token and s.invoice_chat_id:
            send_max(s.max_token, s.max_api, s.invoice_chat_id, msg)
        return
    if request_is_empty(deal):
        # Двойное нажатие после очистки полей — молчим; настоящий пустой запрос (забыли заполнить) — сообщаем в группу.
        if recent_duplicate(conn, deal_id, minutes=3):
            logger.info("запрос счёта: сделка %s — поля уже очищены прошлым запросом, повтор пропущен", deal_id)
            return
        note = (f"⚠️ Запрос счёта по сделке №{(deal.get('attributes') or {}).get('number') or deal_id} НЕ отправлен: "
                f"не заполнено «Кол-во ед» (и нет доставки). Менеджер: {', '.join(managers) or 'не указан'}. "
                "Заполните поля и нажмите кнопку ещё раз.")
        conn.execute("INSERT INTO invoice_requests (deal_id, created_at, status, text, kind, error) VALUES (?, ?, 'empty', ?, 'invoice', ?)",
                     (deal_id, datetime.now(timezone.utc).isoformat(), note, note))
        conn.commit()
        if s.invoice_max_send and s.max_token and s.invoice_chat_id:
            send_max(s.max_token, s.max_api, s.invoice_chat_id, note)
        logger.warning("запрос счёта: сделка %s пустая: %s", deal_id, note)
        return
    text = build_text(deal, managers, deal_id, company, inn, transports, extra)
    if recent_duplicate(conn, deal_id, text=text):
        logger.info("запрос счёта: сделка %s — такой же запрос уже отправлен за последние %s мин, повтор не шлём", deal_id, DEDUP_MIN)
        return
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute("INSERT INTO invoice_requests (deal_id, created_at, status, text) VALUES (?, ?, 'new', ?)",
                       (deal_id, now, text))
    conn.commit()
    row_id = cur.lastrowid
    main_sum = deal_sum(deal)
    conn.execute("UPDATE invoice_requests SET total = ? WHERE id = ?", (None if main_sum is None else main_sum + delivery_sum(deal)[2], row_id))
    conn.commit()
    if not (s.invoice_max_send and s.max_token and s.invoice_chat_id):
        conn.execute("UPDATE invoice_requests SET status='dry' WHERE id=?", (row_id,))
        conn.commit()
        logger.info("запрос счёта: сделка %s записана без отправки (выключатель или нет настроек MAX)", deal_id)
        return
    sent_ok = False
    try:
        mid = send_max(s.max_token, s.max_api, s.invoice_chat_id, text)
        conn.execute("UPDATE invoice_requests SET status='sent', max_mid=? WHERE id=?", (mid, row_id))
        logger.info("запрос счёта: сделка %s отправлена в MAX (%s)", deal_id, mid)
        sent_ok = True
    except Exception as e:  # noqa: BLE001
        conn.execute("UPDATE invoice_requests SET status='failed', error=? WHERE id=?", (str(e)[:500], row_id))
        logger.warning("запрос счёта: сделка %s — отправка в MAX не удалась (%s)", deal_id, e)
    conn.commit()
    if sent_ok:
        if getattr(s, "invoice_mark_status", True):   # решение владельца 09.12.2026: запрос ушёл помощникам → статус сделки «Счет выставлен»
            try:
                from app import period_close
                if period_close.set_status(client, deal_id, period_close.STATUS_INVOICED):
                    logger.info("запрос счёта: сделка %s — статус «Счет выставлен»", deal_id)
                else:
                    logger.warning("запрос счёта: сделка %s — статус «Счет выставлен» не поставился", deal_id)
            except Exception:  # noqa: BLE001 — запрос помощникам уже ушёл, статус не должен его ломать
                logger.exception("запрос счёта: сделка %s — статус не поставлен", deal_id)
        write_invoice_sum(client, deal_id, None if main_sum is None else main_sum + delivery_sum(deal)[2])
        confirm_to_manager(conn, s, client, deal, deal_id, company, transports)
        if getattr(s, "invoice_clear_fields", False):
            left = clear_request_fields(client, deal_id)
            if not left:
                try:
                    from app import freight_deals
                    freight_deals.archive(conn, deal_id, row_id)
                except Exception:  # noqa: BLE001
                    logger.exception("запрос счёта: сделка %s — рейсы в архив не убраны", deal_id)
                logger.info("запрос счёта: сделка %s — поля запроса очищены", deal_id)
            else:
                warn = (f"⚠️ По сделке №{(deal.get('attributes') or {}).get('number') or deal_id} запрос ушёл, но поля не очистились: "
                        f"{', '.join(left)}. Очистите их вручную перед следующим счётом. Менеджер: {', '.join(managers) or 'не указан'}.")
                logger.warning(warn)
                try:
                    send_max(s.max_token, s.max_api, s.invoice_chat_id, warn)
                except Exception:  # noqa: BLE001
                    logger.exception("предупреждение об очистке полей не отправлено")
