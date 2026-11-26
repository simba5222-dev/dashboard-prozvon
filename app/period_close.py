"""Закрытие периода сделки (решения владельца 26.11.2026, план — docs/plan-prodlenie-sdelki.md).

Менеджер ведёт часы («Часы З»), потом переводит сделку на этап «Период закрыт». CRM вызывает вебхук, мы:
  1. перечитываем сделку и проверяем этап (телу чужого вебхука не верим);
  2. считаем: Сумма З = Часы З × Ставка З, остаток = Сумма платежей − Сумма З;
  3. отправляем помощнику запрос УПД с рапортом и суммами (кнопка «Запросить УПД» больше не нужна);
  4. создаём новую сделку с теми же данными (этап «Новая»);
  5. переносим остаток: положительный — разбиением настоящих платежей, отрицательный (долг) — записью в журнал поправок;
  6. ставим старой сделке статус «ДОЛГ !!!», если остаток отрицательный.
На этапе «Работа завершена» новая сделка НЕ создаётся.

Каждый шаг включается своим выключателем (по умолчанию всё выключено, а «показ» — сообщение владельцу о том, что было бы сделано).
Событие обрабатывается один раз на сделку и этап (замок в базе); сторож (`scripts/period_close_sweep.py`) подбирает потерянные
вебхуки, повторяет УПД без рапорта и не даёт процессу «зависнуть» молча.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.deal_company_sync import extract_deal_id

logger = logging.getLogger("period_close")

STAGE_PERIOD_CLOSED = "173"      # « Период закрыт»: продолжение сделки создаётся
STAGE_FINISHED = "6523"          # «Работа завершена»: продолжения нет
STAGE_NEW = "119"                # «Новая»: этап новой сделки (решение владельца)
STATUS_DEBT = "4173"             # статус сделки «ДОЛГ !!!»
STAGE_NAMES = {STAGE_PERIOD_CLOSED: "Период закрыт", STAGE_FINISHED: "Работа завершена"}
DEAL_URL = "https://app.synergycrm.ru/deals/{}"

F_HOURS, F_RATE, F_SUM = "custom-11379", "custom-83", "custom-11983"
F_START, F_END = "custom-11912", "custom-11913"
# Поля, которые новая сделка получает как у прежней (адрес, ставки, юр. лица, формы оплаты, ИНН, исполнитель).
COPY_FIELDS = ("custom-77", "custom-83", "custom-84", "custom-98", "custom-99", "custom-102", "custom-103", "custom-11914",
               "custom-16356", "custom-16357")

SCHEMA = """
CREATE TABLE IF NOT EXISTS period_closings (
    deal_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,            -- processing | shown | done | failed
    mode TEXT,                       -- show | live
    hours REAL, rate REAL, sum_z REAL, paid REAL, balance REAL,
    upd_status TEXT,                 -- sent | noreport | skipped | failed
    child_deal_id TEXT, child_number TEXT,
    transfer TEXT,                   -- что перенесено (текст)
    note TEXT,
    PRIMARY KEY (deal_id, stage_id)
);
CREATE TABLE IF NOT EXISTS period_meta (k TEXT PRIMARY KEY, v TEXT);
"""


def connect_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.executescript(SCHEMA)
    return conn


# ───────────── расчёты (чистые функции) ─────────────

def num(v: Any) -> float | None:
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def money(v: float) -> str:
    txt = f"{abs(v):,.2f}".replace(",", " ").replace(".", ",")
    return ("−" if v < 0 else "") + (txt[:-3] if txt.endswith(",00") else txt) + " ₽"


def facts(customs: dict[str, Any], paid: float) -> dict[str, float | None]:
    """Часы, ставка, Сумма З (часы × ставка, как формула CRM), оплачено, остаток (оплачено − Сумма З, как «Остаток руб З»)."""
    hours, rate = num(customs.get(F_HOURS)), num(customs.get(F_RATE))
    sum_z = round(hours * rate, 2) if hours is not None and rate is not None else None
    balance = round(paid - sum_z, 2) if sum_z is not None else None
    return {"hours": hours, "rate": rate, "sum_z": sum_z, "paid": round(paid, 2), "balance": balance}


def decide(balance: float | None) -> tuple[str, float]:
    """Что делать с остатком: surplus — переплата переезжает разбиением платежей; debt — долг уходит в журнал поправок."""
    if balance is None:
        return "unknown", 0.0
    if balance > 0.004:
        return "surplus", round(balance, 2)
    if balance < -0.004:
        return "debt", round(-balance, 2)
    return "zero", 0.0


def paid_income(payments: list[dict]) -> float:
    return round(sum(float(p["attributes"].get("amount") or 0) for p in payments
                     if p["attributes"].get("direction") == "income" and p["attributes"].get("status") == "executed"), 2)


def plan_split(payments: list[dict], amount: float) -> list[dict]:
    """Какие платежи (или их части) переезжают в новую сделку. Берём с самых свежих: ранние оплаты остаются за уже отработанное.
    Возвращает [{id, amount, whole}]; сумма частей равна `amount`. Если платежей меньше суммы — ValueError."""
    pool = [p for p in payments if p["attributes"].get("direction") == "income" and p["attributes"].get("status") == "executed"]
    pool.sort(key=lambda p: (p["attributes"].get("operation-accounted-at") or p["attributes"].get("operation-created-at") or "", str(p["id"])),
              reverse=True)
    left, out = round(amount, 2), []
    for p in pool:
        if left <= 0.004:
            break
        have = round(float(p["attributes"].get("amount") or 0), 2)
        take = round(min(have, left), 2)
        if take > 0:
            out.append({"id": str(p["id"]), "amount": take, "whole": abs(take - have) < 0.005})
            left = round(left - take, 2)
    if left > 0.004:
        raise ValueError(f"платежей на {amount - left:.2f} ₽, а переносить {amount:.2f} ₽")
    return out


def next_day(iso: Any, fallback: date | None = None) -> str:
    """Следующий день после «Окончания работ» старой сделки (дата в формате CRM)."""
    try:
        d = datetime.fromisoformat(str(iso)[:10]).date() + timedelta(days=1)
    except ValueError:
        d = fallback or datetime.now(timezone(timedelta(hours=3))).date()
    return f"{d.isoformat()}T00:00:00.000+03:00"


def child_payload(parent: dict[str, Any], parent_id: str, rels: dict[str, str | None]) -> dict[str, Any]:
    """Тело новой сделки. `rels`: company, contact, responsible, source, stage_category, transport_type, org_detail (id или None)."""
    pa = parent.get("attributes") or {}
    cu = pa.get("customs") or {}
    customs: dict[str, Any] = {k: cu[k] for k in COPY_FIELDS if cu.get(k) not in (None, "", [])}
    customs[F_START] = next_day(cu.get(F_END))
    customs["custom-26751"] = f"Продолжение сделки №{pa.get('number') or parent_id}. {DEAL_URL.format(parent_id)}"
    relationships: dict[str, Any] = {"stage": {"data": {"type": "deal-stages", "id": STAGE_NEW}}}
    for name, typ, key in (("company", "companies", "company"), ("contact", "contacts", "contact"), ("responsible", "users", "responsible"),
                           ("source", "sources", "source"), ("stage-category", "deal-stage-categories", "stage_category"),
                           ("transport-type", "transport-types", "transport_type"), ("org-detail", "org-details", "org_detail")):
        if rels.get(key):
            relationships[name] = {"data": {"type": typ, "id": str(rels[key])}}
    return {"data": {"type": "deals", "attributes": {"customs": customs}, "relationships": relationships}}


def report_text(deal: dict[str, Any], stage_id: str, f: dict[str, Any], kind: str, amount: float, *, client: str, transports: list[str],
                moves: list[dict] | None, upd: str, mode: str, will_create: bool, unallocated: tuple[int, float] = (0, 0.0)) -> str:
    a = deal.get("attributes") or {}
    head = "🔎 ПОКАЗ (в CRM ничего не меняю)" if mode == "show" else "✅ Выполнено"
    lines = [f"{head}: сделка №{a.get('number')} переведена на «{STAGE_NAMES.get(stage_id, stage_id)}»",
             f"Клиент: {client or 'не указан'}; транспорт: {', '.join(transports) or 'не указан'}"]
    if f["sum_z"] is None:
        lines.append("⚠️ Не хватает «Часы З» или «Ставка З»: сумма не посчитана.")
    else:
        lines.append(f"Отработано: {f['hours']:g} ч × {money(f['rate'])} = {money(f['sum_z'])}")
        lines.append(f"Оплачено по сделке: {money(f['paid'])}; остаток {money(f['balance'])}")
    finished = stage_id == STAGE_FINISHED
    if kind == "surplus" and finished:
        lines.append(f"→ Остаток {money(amount)} остаётся на сделке (новой сделки нет): вернуть клиенту или зачесть в другой сделке — решает менеджер.")
    elif kind == "debt" and finished:
        lines.append(f"→ ДОЛГ клиента {money(amount)}: новой сделки нет, долг остаётся на этой сделке, поставлю статус «ДОЛГ !!!»")
    elif kind == "surplus":
        parts = "; ".join(f"платёж №{m['id']}: {money(m['amount'])}" + (" целиком" if m["whole"] else " (делю)") for m in (moves or []))
        lines.append(f"→ Переплату {money(amount)} перенесу в новую сделку разбиением платежей: {parts}")
    elif kind == "debt":
        lines.append(f"→ ДОЛГ клиента {money(amount)}: перенесу в новую сделку записью поправки, старой сделке поставлю статус «ДОЛГ !!!»")
    elif kind == "zero":
        lines.append("→ Остаток нулевой, переносить нечего.")
    if stage_id == STAGE_PERIOD_CLOSED:
        lines.append("→ Новая сделка (этап «Новая»): " + ("создаю" if will_create else "не создаётся (выключено)") +
                     "; начало работ — следующий день после окончания, часы и реализация пустые.")
    else:
        lines.append("→ Новая сделка не создаётся (работа завершена).")
    if unallocated[0]:
        lines.append(f"⚠️ У этого клиента {unallocated[0]} платежей без сделки на {money(unallocated[1])}: сначала разнесите их, "
                     "иначе «оплачено» занижено и остаток посчитан неверно.")
    lines.append(f"УПД помощнику: {upd}")
    lines.append(DEAL_URL.format(deal.get("id") or ""))
    return "\n".join(lines)


# ───────────── обработка ─────────────

def claim(conn: sqlite3.Connection, deal_id: str, stage_id: str) -> bool:
    """Одно закрытие периода обрабатывается один раз: PRIMARY KEY не пускает второй одновременный или повторный вызов."""
    try:
        conn.execute("INSERT INTO period_closings (deal_id, stage_id, created_at, status) VALUES (?, ?, ?, 'processing')",
                     (str(deal_id), str(stage_id), datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def release_failed(conn: sqlite3.Connection, deal_id: str, stage_id: str, why: str) -> None:
    conn.execute("UPDATE period_closings SET status='failed', note=? WHERE deal_id=? AND stage_id=?", (why[:500], str(deal_id), str(stage_id)))
    conn.commit()


def deal_stage_id(deal_resource: dict[str, Any]) -> str:
    return str((((deal_resource.get("relationships") or {}).get("stage") or {}).get("data") or {}).get("id") or "")


def rel_id(resource: dict[str, Any], name: str) -> str | None:
    d = ((resource.get("relationships") or {}).get(name) or {}).get("data")
    return str(d["id"]) if isinstance(d, dict) and d.get("id") else None


def unallocated_payments(conn: sqlite3.Connection, inn: Any) -> tuple[int, float]:
    """Платежи этого клиента (по ИНН плательщика), которые ещё не разнесены по сделкам: из копии страницы разноски."""
    digits = re.sub(r"\D", "", str(inn or ""))
    if not digits:
        return 0, 0.0
    try:
        row = conn.execute("SELECT count(*), COALESCE(SUM(amount), 0) FROM pay_cache WHERE direction = 'income' AND payer_inn = ? "
                           "AND (deal_id IS NULL OR deal_id = '') AND status != 'executed'", (digits,)).fetchone()
        return int(row[0]), float(row[1])
    except sqlite3.Error:
        return 0, 0.0


def process(conn: sqlite3.Connection, s: Any, client: Any, deal_id: str, *, notify: Any = None, source: str = "hook") -> str:
    """Обработать закрытие периода по сделке. Возвращает итог одной строкой (для журнала и тестов)."""
    from app import payments_ui
    from app.invoice_request import field, plain
    from app.upd_request import pick_report

    deal = client.get(f"deals/{deal_id}", include="stage,status").get("data") or {}
    stage_id = deal_stage_id(deal)
    if stage_id not in STAGE_NAMES:
        return f"сделка {deal_id}: этап {stage_id or '—'}, не «Период закрыт» и не «Работа завершена» — пропуск"
    if not claim(conn, deal_id, stage_id):
        return f"сделка {deal_id}: этот этап уже обработан — повтор пропущен"
    live = bool(getattr(s, "period_upd_auto", False) or getattr(s, "period_create_deal", False) or getattr(s, "period_transfer", False))
    try:
        deal["id"] = str(deal_id)
        cu = (deal.get("attributes") or {}).get("customs") or {}
        payments = payments_ui.deal_payments(client, deal_id)
        f = facts(cu, paid_income(payments))
        kind, amount = decide(f["balance"])
        moves, moves_err = [], ""
        if kind == "surplus":
            try:
                moves = plan_split(payments, amount)
            except ValueError as e:
                moves_err = str(e)
        company = ""
        try:
            cs = client.get(f"deals/{deal_id}/companies").get("data") or []
            company = str((cs[0].get("attributes") or {}).get("name") or "") if cs else ""
        except Exception:  # noqa: BLE001
            logger.info("период: компания сделки %s не прочитана", deal_id)
        transports: list[str] = []
        try:
            from app.invoice_request import transport_name
            trs = client.get(f"deals/{deal_id}/transports", include="transport-type")
            types = {i["id"]: (i.get("attributes") or {}).get("name") for i in trs.get("included") or [] if i.get("type") == "transport-types"}
            transports = [n for n in (transport_name(t, types) for t in trs.get("data") or []) if n]
        except Exception:  # noqa: BLE001
            logger.info("период: транспорт сделки %s не прочитан", deal_id)
        docs = client.get(f"deals/{deal_id}/documents").get("data") or []
        upd = "рапорт найден" if pick_report(docs) else "рапорта в «Документах» нет"
        if getattr(s, "period_upd_auto", False):
            upd = _send_upd(conn, s, deal_id, upd)
        will_create = stage_id == STAGE_PERIOD_CLOSED and bool(getattr(s, "period_create_deal", False))
        mode = "live" if live else "show"
        text = report_text(deal, stage_id, f, kind, amount, client=company, transports=transports, moves=moves, upd=upd + ("" if not getattr(s, "period_upd_auto", False) else "; отправляю"), mode=mode, will_create=will_create,
                           unallocated=unallocated_payments(conn, cu.get("custom-16356")))
        if moves_err:
            text += f"\n⚠️ Перенос переплаты невозможен: {moves_err}"
        conn.execute("UPDATE period_closings SET status=?, mode=?, hours=?, rate=?, sum_z=?, paid=?, balance=?, note=? WHERE deal_id=? AND stage_id=?",
                     ("shown" if not live else "processing", mode, f["hours"], f["rate"], f["sum_z"], f["paid"], f["balance"], f"{source}: {kind} {amount}", str(deal_id), stage_id))
        conn.commit()
        if notify:
            notify(text)
        return text
    except Exception as e:  # noqa: BLE001 — не знаем, что успело: не повторяем вслепую, зовём человека
        logger.exception("период: сделка %s не обработана", deal_id)
        release_failed(conn, deal_id, stage_id, str(e))
        if notify:
            notify(f"⚠️ Закрытие периода по сделке {deal_id} не обработано: {str(e)[:200]}. Проверьте вручную.")
        return f"ошибка: {e}"


def _send_upd(conn: sqlite3.Connection, s: Any, deal_id: str, base: str) -> str:
    """Запрос УПД помощнику тем же кодом, что раньше жил за кнопкой: рапорт файлом, данные сделки, сумма УПД."""
    from app import upd_request
    try:
        upd_request._handle_locked(deal_id, s, conn)
        row = conn.execute("SELECT status FROM invoice_requests WHERE deal_id = ? AND kind = 'upd' ORDER BY id DESC LIMIT 1", (str(deal_id),)).fetchone()
        st = row[0] if row else "?"
        return {"sent": "отправлен помощнику", "noreport": "НЕ отправлен: нет рапорта (проверю повторно)", "dry": "записан без отправки",
                "failed": "не отправился (ошибка)"}.get(st, f"{base}; статус {st}")
    except Exception as e:  # noqa: BLE001
        logger.exception("период: УПД по сделке %s", deal_id)
        return f"ошибка при запросе: {str(e)[:100]}"


def handle_webhook_sync(payload: dict) -> None:
    """Вебхук CRM «сделка переведена на этап». Номер сделки берём из тела, всё остальное (этап, часы, суммы) — из CRM."""
    from app.collector import SynergyClient
    from app.config import get_settings
    from app.invoice_request import connect, send_max

    deal_id = extract_deal_id(payload)
    if not deal_id:
        logger.warning("период: в теле вебхука нет номера сделки: %.300s", payload)
        return
    s = get_settings()
    if not getattr(s, "period_close_enabled", False):
        logger.info("период: обработка выключена (DASH_PERIOD_CLOSE_ENABLED), сделка %s", deal_id)
        return
    conn = connect_db(connect(s.db_path))
    client = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                           min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)

    def notify(text: str) -> None:
        if s.max_token and s.period_notify_user:
            try:
                import httpx
                from app.invoice_request import CA_BUNDLE
                httpx.post(f"{s.max_api.rstrip('/')}/messages", params={"user_id": s.period_notify_user}, json={"text": text},
                           headers={"Authorization": s.max_token}, timeout=20.0,
                           verify=str(CA_BUNDLE) if CA_BUNDLE.exists() else True)
            except Exception:  # noqa: BLE001
                logger.exception("период: уведомление не отправлено")

    logger.info("период: %s", process(conn, s, client, deal_id, notify=notify).splitlines()[0])


# ───────────── сторож ─────────────

def stage_deal_ids(client: Any, stage_id: str, max_pages: int = 20) -> list[str]:
    """Все сделки этапа (страницы по 50). Только для небольших этапов: у «Работа завершена» их 55 тысяч, его не листаем."""
    ids: list[str] = []
    for page in range(1, max_pages + 1):
        r = client.get(f"deal-stages/{stage_id}/deals", sort="-updated-at", **({"page[number]": page} if page > 1 else {}))
        got = [str(x["id"]) for x in r.get("data") or []]
        new = [i for i in got if i not in ids]
        ids.extend(new)
        total = (r.get("meta") or {}).get("record-count")
        if not new or (total is not None and len(ids) >= int(total)):
            break
    return ids


def sweep(conn: sqlite3.Connection, s: Any, client: Any, notify: Any = None) -> str:
    """Подобрать закрытия периода, о которых не пришёл вебхук (вебхук CRM может потеряться), и «освежить» память:
    сделка, ушедшая с этапа, при возврате на него снова считается новым закрытием.

    Первый запуск только запоминает 118 уже закрытых сделок (`baseline`), ничего не обрабатывая. Этап «Работа завершена» не листаем
    (55 тысяч сделок, а наши пересчёты платежей меняют дату правки старых): для него события приходят только вебхуком."""
    stage = STAGE_PERIOD_CLOSED
    ids = stage_deal_ids(client, stage)
    known = {r[0] for r in conn.execute("SELECT deal_id FROM period_closings WHERE stage_id = ?", (stage,))}
    baseline_done = conn.execute("SELECT v FROM period_meta WHERE k = 'baseline_173'").fetchone()
    if not baseline_done:
        now = datetime.now(timezone.utc).isoformat()
        conn.executemany("INSERT OR IGNORE INTO period_closings (deal_id, stage_id, created_at, status, note) VALUES (?, ?, ?, 'baseline', 'уже было до запуска')",
                         [(i, stage, now) for i in ids])
        conn.execute("INSERT OR REPLACE INTO period_meta (k, v) VALUES ('baseline_173', ?)", (now,))
        conn.commit()
        return f"сторож: запомнил {len(ids)} уже закрытых сделок, ничего не обрабатывал"
    out = []
    for deal_id in [i for i in ids if i not in known]:
        out.append(process(conn, s, client, deal_id, notify=notify, source="sweep").splitlines()[0])
    gone = known - set(ids)
    if gone:
        conn.executemany("DELETE FROM period_closings WHERE deal_id = ? AND stage_id = ?", [(g, stage) for g in gone])
    conn.execute("DELETE FROM period_closings WHERE stage_id = ? AND created_at < ?",
                 (STAGE_FINISHED, (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()))
    conn.commit()
    return f"сторож: на этапе {len(ids)} сделок, новых {len(out)}, ушло с этапа {len(gone)}" + ("; " + " | ".join(out) if out else "")
