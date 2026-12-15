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
STATUS_PAID = "4130"             # «Оплачено»
STATUS_INVOICED = "4172"         # «Счет выставлен» (владелец переименовал «Частичная оплата», 26.11.2026)
STATUS_NONE = "67"               # «Без статуса»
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
CREATE TABLE IF NOT EXISTS deal_adjust (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id TEXT NOT NULL,
    amount REAL NOT NULL,            -- добавляется к «Сумме платежей» сделки (долг: старой +, новой −)
    reason TEXT, ref_deal TEXT, kind TEXT, created_at TEXT NOT NULL, undone INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_deal_adjust ON deal_adjust(deal_id, ref_deal, kind);
"""


def connect_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    from app import payments_ui
    conn.executescript(SCHEMA)
    conn.executescript(payments_ui.SCHEMA)       # pay_allocations и копии: перенос платежей пишет туда журнал и отмену
    for col in ("child_state TEXT", "steps TEXT"):
        try:
            conn.execute(f"ALTER TABLE period_closings ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    return conn


def adjustment_sum(conn: sqlite3.Connection, deal_id: str) -> float:
    """Поправки сделки к «Сумме платежей» (перенесённый долг). Нет таблицы или записей — 0."""
    try:
        row = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM deal_adjust WHERE deal_id = ? AND undone = 0", (str(deal_id),)).fetchone()
        return round(float(row[0]), 2)
    except sqlite3.Error:
        return 0.0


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


from app.pay_rules import counts_as_paid  # noqa: E402


def paid_income(payments: list[dict]) -> float:
    return round(sum(float(p["attributes"].get("amount") or 0) for p in payments if counts_as_paid(p["attributes"])), 2)


def plan_split(payments: list[dict], amount: float) -> list[dict]:
    """Какие платежи (или их части) переезжают в новую сделку. Берём с самых свежих: ранние оплаты остаются за уже отработанное.
    Возвращает [{id, amount, whole}]; сумма частей равна `amount`. Если платежей меньше суммы — ValueError."""
    pool = [p for p in payments if counts_as_paid(p["attributes"])]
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
        # сделку возвращали на прежний этап (нет рапорта / рапорт не тот): повторный перевод на этап — новое событие
        cur = conn.execute("UPDATE period_closings SET status='processing', created_at=?, steps=NULL, child_deal_id=NULL, child_number=NULL, "
                           "child_state=NULL, upd_status=NULL, transfer=NULL, note=NULL WHERE deal_id=? AND stage_id=? AND status='reverted'",
                           (datetime.now(timezone.utc).isoformat(), str(deal_id), str(stage_id)))
        conn.commit()
        return cur.rowcount == 1


def release_failed(conn: sqlite3.Connection, deal_id: str, stage_id: str, why: str) -> None:
    conn.execute("UPDATE period_closings SET status='failed', note=? WHERE deal_id=? AND stage_id=?", (why[:500], str(deal_id), str(stage_id)))
    conn.commit()


# Synergy отдаёт `data` у связи сделки (этап, статус, клиент, ответственный…) ТОЛЬКО если связь запрошена в include: иначе пусто
# (проверено 26.11.2026; из-за этого «вернуть этап не удалось» писалось при удавшемся возврате). Читаем сделку только так.
DEAL_INCLUDE = "stage,status,company,contact,responsible,source,stage-category,transport-type,org-detail"


def read_deal(client: Any, deal_id: str) -> dict[str, Any]:
    return client.get(f"deals/{deal_id}", include=DEAL_INCLUDE).get("data") or {}


def deal_stage_id(deal_resource: dict[str, Any]) -> str:
    return str((((deal_resource.get("relationships") or {}).get("stage") or {}).get("data") or {}).get("id") or "")


def rel_id(resource: dict[str, Any], name: str) -> str | None:
    d = ((resource.get("relationships") or {}).get(name) or {}).get("data")
    return str(d["id"]) if isinstance(d, dict) and d.get("id") else None


def final_text(deal: dict[str, Any], stage_id: str, f: dict[str, Any], client: str, transports: list[str], done: list[str], upd: str) -> str:
    a = deal.get("attributes") or {}
    lines = [f"✅ Закрытие периода: сделка №{a.get('number')} переведена на «{STAGE_NAMES.get(stage_id, stage_id)}»",
             f"Клиент: {client or 'не указан'}; транспорт: {', '.join(transports) or 'не указан'}"]
    if f["sum_z"] is not None:
        lines += [f"Отработано: {f['hours']:g} ч × {money(f['rate'])} = {money(f['sum_z'])}",
                  f"Оплачено по сделке: {money(f['paid'])}; остаток {money(f['balance'])}"]
    lines.append("Сделано:" if done else "Ничего не менялось.")
    lines += [f"• {x}" for x in done]
    lines.append(f"УПД помощнику: {upd}")
    lines.append(DEAL_URL.format(deal.get("id") or ""))
    return "\n".join(lines)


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


def process(conn: sqlite3.Connection, s: Any, client: Any, deal_id: str, *, notify: Any = None, source: str = "hook", resume: bool = False) -> str:
    """Обработать закрытие периода по сделке. Возвращает итог одной строкой (для журнала и тестов)."""
    from app import payments_ui
    from app.invoice_request import field, plain
    from app.upd_request import pick_report

    deal = read_deal(client, deal_id)
    stage_id = deal_stage_id(deal)
    if stage_id not in STAGE_NAMES:
        return f"сделка {deal_id}: этап {stage_id or '—'}, не «Период закрыт» и не «Работа завершена» — пропуск"
    if resume:    # продолжить остановленное: уже созданная сделка и перенесённое помнятся в `steps`, второй раз не делаются
        row = conn.execute("SELECT status FROM period_closings WHERE deal_id = ? AND stage_id = ?", (str(deal_id), stage_id)).fetchone()
        if not row or row[0] != "failed":
            return f"сделка {deal_id}: продолжать нечего (статус {row[0] if row else 'нет записи'})"
        conn.execute("UPDATE period_closings SET status = 'processing' WHERE deal_id = ? AND stage_id = ?", (str(deal_id), stage_id))
        conn.commit()
    elif not claim(conn, deal_id, stage_id):
        return f"сделка {deal_id}: этот этап уже обработан — повтор пропущен"
    live = bool(getattr(s, "period_upd_auto", False) or getattr(s, "period_create_deal", False) or getattr(s, "period_transfer", False)
                or getattr(s, "period_status", False))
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
        if getattr(s, "period_upd_auto", False):
            from app.upd_request import monitoring_days
            problems, fixes = [], []
            if pick_report(docs) is None:
                problems.append(no_report_reason_text(docs))
                fixes.append("прикрепите рапорт во вкладку «Файлы»")
            if not monitoring_days(cu):      # решение владельца 15.12.2026: период УПД берётся из «Мониторинга», без записей закрывать нельзя
                problems.append("в «Мониторинге» нет записей о днях работы")
                fixes.append("заполните «Мониторинг» (дата и часы по каждому рабочему дню)")
            if problems:
                return reject_closing(conn, s, client, deal, deal_id, stage_id, "; ".join(problems), notify, who="система", fix=" и ".join(fixes))
        upd = "рапорт найден" if pick_report(docs) else "рапорта во вкладке «Файлы» нет"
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
        if live:
            done: list[str] = []
            try:
                if moves_err and kind == "surplus" and getattr(s, "period_transfer", False):
                    raise RuntimeError(f"перенос переплаты невозможен: {moves_err}")
                done, child_id = execute_live(conn, s, client, deal, deal_id, stage_id, f, kind, amount, payments)
            except Exception as e:  # noqa: BLE001 — что успели, то записано в `steps`; дальше человек (resume)
                logger.exception("период: сделка %s, боевые шаги", deal_id)
                done.append(f"⚠️ ОСТАНОВЛЕНО: {str(e)[:200]}. Уже сделанное выше; остальное проверьте вручную.")
                release_failed(conn, deal_id, stage_id, str(e))
            else:
                conn.execute("UPDATE period_closings SET status='done', transfer=? WHERE deal_id=? AND stage_id=?", ("; ".join(done)[:500], str(deal_id), stage_id))
                conn.commit()
            text = final_text(deal, stage_id, f, company, transports, done, upd + ("" if not getattr(s, "period_upd_auto", False) else ""))
        sent = None
        if live and getattr(s, "period_notify_manager", True):
            try:
                from app.invoice_request import send_to_manager
                sent = send_to_manager(conn, s, client, deal, text)
            except Exception:  # noqa: BLE001
                logger.exception("период: сообщение менеджеру")
        if notify and not _same_as_owner(s, sent):     # владелец-он-же-менеджер: одно сообщение, не два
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



# ───────────── боевые шаги ─────────────

def _step_get(conn: sqlite3.Connection, deal_id: str, stage_id: str) -> dict[str, Any]:
    import json
    row = conn.execute("SELECT steps FROM period_closings WHERE deal_id = ? AND stage_id = ?", (str(deal_id), str(stage_id))).fetchone()
    try:
        return json.loads(row[0]) if row and row[0] else {}
    except ValueError:
        return {}


def _step_set(conn: sqlite3.Connection, deal_id: str, stage_id: str, **kv: Any) -> None:
    import json
    steps = _step_get(conn, deal_id, stage_id)
    steps.update(kv)
    conn.execute("UPDATE period_closings SET steps = ? WHERE deal_id = ? AND stage_id = ?", (json.dumps(steps, ensure_ascii=False), str(deal_id), str(stage_id)))
    conn.commit()


def set_status(client: Any, deal_id: str, status_id: str) -> bool:
    """Статус сделки («ДОЛГ !!!», «Оплачено», «Счет выставлен»). Верим только перечитанному."""
    try:
        client.patch(f"deals/{deal_id}/relationships/status", {"data": {"type": "deal-statuses", "id": str(status_id)}})
        cur = rel_id(read_deal(client, deal_id), "status")
        return cur == str(status_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("статус %s сделке %s не поставлен: %s", status_id, deal_id, e)
        return False


def mark_invoiced(client: Any, deal_id: str) -> str:
    """Счёт привязан к сделке → статус «Счет выставлен». Чужие статусы не затираем: ставим только поверх «Без статуса»."""
    try:
        cur = rel_id(read_deal(client, deal_id), "status")
    except Exception as e:  # noqa: BLE001
        return f"Статус не прочитан ({str(e)[:60]})"
    if cur not in (None, STATUS_NONE):
        return "Статус сделки уже стоит, не меняю"
    return "Статус сделки «Счет выставлен» поставлен" if set_status(client, deal_id, STATUS_INVOICED) else "Статус «Счет выставлен» не поставился"


def _relink(client: Any, child_id: str, parent: str, name: str, typ: str, notes: list[str]) -> None:
    """Скопировать связь «многие ко многим» (транспорт, заявка) из прежней сделки в новую; результат проверяем чтением."""
    try:
        have = [str(x["id"]) for x in client.get(f"deals/{parent}/{name}").get("data") or []]
        if not have:
            return
        client.post(f"deals/{child_id}/relationships/{name}", {"data": [{"type": typ, "id": i} for i in have]})
        got = {str(x["id"]) for x in client.get(f"deals/{child_id}/{name}").get("data") or []}
        if not set(have) <= got:
            notes.append(f"{name}: привязалось не всё ({len(got & set(have))} из {len(have)}), проверьте")
    except Exception as e:  # noqa: BLE001
        notes.append(f"{name}: не привязать ({str(e)[:60]}), добавьте вручную")


def create_continuation(conn: sqlite3.Connection, client: Any, parent: dict[str, Any], parent_id: str, stage_id: str) -> tuple[str, str, list[str]]:
    """Новая сделка вместо закрытого периода. Возвращает (id, номер, замечания). Создание НЕ повторяем вслепую: запись `creating`
    ставится до отправки; если процесс упал посередине, сделку ищут руками."""
    row = conn.execute("SELECT child_deal_id, child_number FROM period_closings WHERE deal_id = ? AND stage_id = ?", (str(parent_id), str(stage_id))).fetchone()
    if row and row[0]:
        return str(row[0]), str(row[1] or row[0]), ["сделка уже была создана"]
    cur = conn.execute("UPDATE period_closings SET child_state = 'creating' WHERE deal_id = ? AND stage_id = ? AND (child_state IS NULL OR child_state = 'failed_safe')", (str(parent_id), str(stage_id)))
    conn.commit()
    if cur.rowcount != 1:
        raise RuntimeError("создание новой сделки уже начиналось и не подтверждено: проверьте сделки клиента вручную, второй раз не создаю")
    rels = {k: rel_id(parent, k) for k in ("company", "contact", "responsible", "source", "stage-category", "transport-type", "org-detail")}
    body = child_payload(parent, parent_id, {"company": rels["company"], "contact": rels["contact"], "responsible": rels["responsible"],
                                              "source": rels["source"], "stage_category": rels["stage-category"],
                                              "transport_type": rels["transport-type"], "org_detail": rels["org-detail"]})
    try:
        made = client.post_once("deals", body)["data"]
    except Exception as e:  # noqa: BLE001
        # отказ CRM 4xx — сделка точно не создана, повторить безопасно; таймаут/5xx/сеть — могла создаться: вслепую не повторяем
        code = getattr(getattr(e, "response", None), "status_code", None)
        state = "failed_safe" if code is not None and 400 <= code < 500 and code != 429 else "failed"
        conn.execute("UPDATE period_closings SET child_state = ?, note = ? WHERE deal_id = ? AND stage_id = ?", (state, f"создание: {str(e)[:200]}", str(parent_id), str(stage_id)))
        conn.commit()
        raise
    child_id = str(made["id"])
    number = str((made.get("attributes") or {}).get("number") or child_id)
    conn.execute("UPDATE period_closings SET child_deal_id = ?, child_number = ?, child_state = 'created' WHERE deal_id = ? AND stage_id = ?",
                 (child_id, number, str(parent_id), str(stage_id)))
    conn.commit()
    notes: list[str] = []
    back = read_deal(client, child_id)
    bcu = (back.get("attributes") or {}).get("customs") or {}
    pcu = (parent.get("attributes") or {}).get("customs") or {}
    if deal_stage_id(back) != STAGE_NEW:
        notes.append("этап новой сделки не «Новая», проверьте")
    if num(bcu.get(F_RATE)) != num(pcu.get(F_RATE)) or rel_id(back, "company") != rels["company"]:
        notes.append("в новой сделке не совпали ставка З или клиент, проверьте")
    try:
        for p in client.get(f"deals/{parent_id}/performers").get("data") or []:
            client.post(f"deals/{child_id}/relationships/performers", {"data": [{"type": p["type"], "id": str(p["id"])}]})
    except Exception as e:  # noqa: BLE001
        notes.append(f"соисполнители не перенесены ({str(e)[:60]})")
    _relink(client, child_id, parent_id, "transports", "transports", notes)
    _relink(client, child_id, parent_id, "orders", "orders", notes)
    try:
        client.post(f"deals/{child_id}/relationships/deals", {"data": [{"type": "deals", "id": str(parent_id)}]})
    except Exception as e:  # noqa: BLE001
        notes.append(f"связь с прежней сделкой не поставилась ({str(e)[:60]})")
    return child_id, number, notes


def _payment_rel(client: Any, pid: str, name: str) -> str | None:
    d = client.get(f"invoice-payments/{pid}", include="invoice").get("data") or {}
    return rel_id(d, name)


def _rollback_moves(client: Any, parent_id: str, done: list[dict[str, Any]]) -> None:
    from app import payments_ui as pu
    for m in reversed(done):
        try:
            if m["kind"] == "whole":
                client.patch(f"invoice-payments/{m['id']}", {"data": {"type": "invoice-payments", "id": m["id"],
                             "relationships": {"deal": {"data": {"type": "deals", "id": str(parent_id)}}}}})
                if m.get("invoice"):
                    client.patch(f"invoice-payments/{m['id']}", {"data": {"type": "invoice-payments", "id": m["id"],
                                 "relationships": {"invoice": {"data": {"type": "invoices", "id": m["invoice"]}}}}})
            else:
                pu._delete(client, f"invoice-payments/{m['new']}")
                client.patch(f"invoice-payments/{m['id']}", {"data": {"type": "invoice-payments", "id": m["id"],
                             "attributes": {"amount": m["orig_amount"], "description": m["orig_description"]}}})
        except Exception:  # noqa: BLE001
            logger.exception("откат переноса: платёж %s не возвращён, проверьте вручную", m.get("id"))


def transfer_surplus(conn: sqlite3.Connection, client: Any, parent_id: str, child_id: str, moves: list[dict[str, Any]], user: str = "закрытие периода") -> list[str]:
    """Переплату — в новую сделку разбиением настоящих платежей (как делали вручную): целый платёж меняет сделку, из большего
    вырезается часть. Любой сбой откатывает уже перенесённое. Журнал — в pay_allocations (action 'carry')."""
    import json
    import uuid
    from app import payments_ui as pu
    grp, marker = uuid.uuid4().hex[:12], None
    marker = f"[перенос остатка {grp}]"
    done: list[dict[str, Any]] = []
    out: list[str] = []
    try:
        for m in moves:
            with pu._Busy(conn, m["id"]):
                a, ids = pu._full_payment(client, m["id"])
                if str(ids["deal_id"]) != str(parent_id):
                    raise RuntimeError(f"платёж №{a.get('number')} уже не привязан к закрываемой сделке, перенос остановлен")
                have = round(float(a["amount"]), 2)
                invoice = _payment_rel(client, m["id"], "invoice")
                if m["whole"] and abs(have - m["amount"]) < 0.005:
                    if invoice:     # сделка платежа должна совпадать со сделкой счёта: сначала отвязываем счёт
                        client.patch(f"invoice-payments/{m['id']}", {"data": {"type": "invoice-payments", "id": m["id"], "relationships": {"invoice": {"data": None}}}})
                    client.patch(f"invoice-payments/{m['id']}", {"data": {"type": "invoice-payments", "id": m["id"],
                                 "attributes": {"description": ((a.get("description") or "") + f" {marker} Перенесён в сделку №{child_id}.").strip()},
                                 "relationships": {"deal": {"data": {"type": "deals", "id": str(child_id)}}}}})
                    rec = {"kind": "whole", "id": m["id"], "invoice": invoice}
                    done.append(rec)
                    out.append(f"платёж №{a.get('number')} целиком ({pu_money(have)})")
                else:
                    base = {"direction": "income", "payment-type": a.get("payment-type") or "non_cash", "purpose": a.get("purpose") or "",
                            "operation-created-at": a.get("operation-created-at"), "operation-accounted-at": a.get("operation-accounted-at")}
                    if a.get("customs"):
                        base["customs"] = {k: v for k, v in a["customs"].items() if v not in (None, "")}
                    attrs = {**base, "amount": m["amount"], "status": "executed",
                             "description": f"{marker} Часть платежа №{a.get('number')} на {have:,.2f} ₽, перенесена в сделку №{child_id}.".replace(",", " ")}
                    new = pu._create_payment(client, attrs, pu._rel(ids, child_id), marker)
                    rec = {"kind": "part", "id": m["id"], "new": new, "orig_amount": have, "orig_description": a.get("description") or ""}
                    done.append(rec)
                    client.patch(f"invoice-payments/{m['id']}", {"data": {"type": "invoice-payments", "id": m["id"],
                                 "attributes": {"amount": round(have - m["amount"], 2), "description": ((a.get("description") or "") + f" {marker} Часть {m['amount']:,.2f} ₽ перенесена в сделку №{child_id}.".replace(",", " ")).strip()}}})
                    out.append(f"платёж №{a.get('number')}: {pu_money(m['amount'])} из {pu_money(have)}")
                conn.execute("INSERT INTO pay_allocations (grp, ts, user, action, payment_id, deal_id, amount, orig_amount, new_payment_id, note, invoice_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (grp, datetime.now(timezone.utc).isoformat(), user, "carry", m["id"], str(child_id), m["amount"], have, rec.get("new"),
                              json.dumps({"from": str(parent_id), **rec}, ensure_ascii=False), rec.get("invoice")))
                conn.commit()
                if invoice:
                    pu._touch_invoice(client, invoice)
    except Exception:
        _rollback_moves(client, parent_id, done)
        conn.execute("DELETE FROM pay_allocations WHERE grp = ?", (grp,))
        conn.commit()
        raise
    return out


def pu_money(v: float) -> str:
    return money(v)


def transfer_debt(conn: sqlite3.Connection, client: Any, parent_id: str, child_id: str, amount: float) -> str:
    """Долг клиента переезжает в новую сделку поправками к «Сумме платежей»: у старой +долг (остаток 0), у новой −долг.
    Повтор безопасен: уникальный индекс не даст записать поправку дважды."""
    from app import payments_ui as pu
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("INSERT OR IGNORE INTO deal_adjust (deal_id, amount, reason, ref_deal, kind, created_at) VALUES (?, ?, ?, ?, 'debt_out', ?)",
                 (str(parent_id), amount, f"долг перенесён в сделку {child_id}", str(child_id), now))
    conn.execute("INSERT OR IGNORE INTO deal_adjust (deal_id, amount, reason, ref_deal, kind, created_at) VALUES (?, ?, ?, ?, 'debt_in', ?)",
                 (str(child_id), -amount, f"долг из сделки {parent_id}", str(parent_id), now))
    conn.commit()
    for d in (parent_id, child_id):
        try:
            pu._recount_deal(client, d, conn)
        except Exception:  # noqa: BLE001 — таймер подхватит через 10 минут, поправка уже записана
            logger.exception("пересчёт суммы платежей сделки %s после переноса долга", d)
    return f"долг {money(amount)} перенесён поправкой"


def execute_live(conn: sqlite3.Connection, s: Any, client: Any, deal: dict[str, Any], deal_id: str, stage_id: str, f: dict[str, Any],
                 kind: str, amount: float, payments: list[dict]) -> tuple[list[str], str | None]:
    """Боевые шаги закрытия периода в нужном порядке. Возвращает (что сделано, id новой сделки). Каждый шаг помнит результат
    (`steps`): повторный запуск не создаёт и не переносит второй раз."""
    done: list[str] = []
    steps = _step_get(conn, deal_id, stage_id)
    child_id = steps.get("child")
    if stage_id == STAGE_PERIOD_CLOSED and getattr(s, "period_create_deal", False) and not child_id:
        child_id, number, notes = create_continuation(conn, client, deal, deal_id, stage_id)
        _step_set(conn, deal_id, stage_id, child=child_id, child_number=number)
        done.append(f"создана новая сделка №{number} (этап «Новая»)")
        done += [f"⚠️ {n}" for n in notes]
    if child_id and getattr(s, "period_transfer", False):
        if kind == "surplus" and not steps.get("surplus"):
            moves = plan_split(payments, amount)
            parts = transfer_surplus(conn, client, deal_id, child_id, moves)
            for d in (deal_id, child_id):
                try:
                    from app import payments_ui as pu
                    pu._recount_deal(client, d, conn)
                except Exception:  # noqa: BLE001
                    logger.exception("пересчёт суммы платежей сделки %s", d)
            _step_set(conn, deal_id, stage_id, surplus=amount)
            done.append(f"переплата {money(amount)} перенесена в новую сделку: " + "; ".join(parts))
        elif kind == "debt" and not steps.get("debt"):
            done.append(transfer_debt(conn, client, deal_id, child_id, amount))
            _step_set(conn, deal_id, stage_id, debt=amount)
    if getattr(s, "period_status", False) and not steps.get("status") and kind in ("debt", "surplus", "zero"):
        want = STATUS_DEBT if kind == "debt" else STATUS_PAID
        try:
            prev = rel_id(read_deal(client, deal_id), "status")
        except Exception:  # noqa: BLE001
            prev = None
        _step_set(conn, deal_id, stage_id, prev_status=prev)
        ok = set_status(client, deal_id, want)
        done.append(f"сделке поставлен статус «{'ДОЛГ !!!' if kind == 'debt' else 'Оплачено'}»" if ok else "⚠️ статус сделке не поставился")
        if ok:
            _step_set(conn, deal_id, stage_id, status=want)
        if child_id and kind == "debt" and getattr(s, "period_transfer", False):
            if set_status(client, child_id, STATUS_DEBT):
                done.append("новой сделке тоже поставлен статус «ДОЛГ !!!» (долг перенесён)")
    return done, child_id



# ───────────── возврат сделки на прежний этап (нет рапорта / рапорт не тот) ─────────────

def no_report_reason_text(docs: list[dict[str, Any]]) -> str:
    from app.upd_request import no_report_reason
    return no_report_reason(docs)


def unlock_deal(client: Any, s: Any, deal_id: str) -> str:
    """Снять «запрет редактирования», если известно, чем он включается (поле сделки). Возвращает пояснение для журнала."""
    field_id = getattr(s, "period_unlock_field", "") or ""
    if not field_id:
        return "запрет не снимался (поле запрета не настроено)"
    value = getattr(s, "period_unlock_value", "") or None
    client.patch(f"deals/{deal_id}", {"data": {"type": "deals", "id": str(deal_id), "attributes": {"customs": {field_id: value}}}})
    return f"запрет редактирования снят ({field_id})"


def revert_stage(client: Any, s: Any, deal_id: str) -> tuple[bool, str, str]:
    """Вернуть сделку на прежний этап: снять запрет редактирования, сменить этап, проверить чтением.
    Возвращает (получилось, название этапа, пояснение). Сбой — не молчок: пояснение попадёт менеджеру и владельцу."""
    target = str(getattr(s, "period_return_stage", "") or "15770")
    name = {"15770": "Работаем", "119": "Новый"}.get(target, f"этап {target}")
    try:
        note = unlock_deal(client, s, deal_id)
    except Exception as e:  # noqa: BLE001
        return False, name, f"не удалось снять запрет редактирования ({str(e)[:100]})"
    try:
        client.patch(f"deals/{deal_id}/relationships/stage", {"data": {"type": "deal-stages", "id": target}})
        now = deal_stage_id(read_deal(client, deal_id))
    except Exception as e:  # noqa: BLE001
        return False, name, f"этап не сменился ({str(e)[:100]}); {note}. Если сделка защищена от редактирования, снимите запрет вручную"
    if now != target:
        return False, name, f"CRM не приняла смену этапа (сейчас этап {now}); {note}. Возможно, сделка защищена от редактирования"
    return True, name, note


def manager_line(client: Any, deal: dict[str, Any]) -> str:
    """Строка «Менеджер: ФИО» для сообщений владельцу (07.12.2026: по сообщению «возвращена на этап» было не понять, чья сделка).
    Не прочитали — пишем об этом прямо, а не молчим."""
    uid = rel_id(deal, "responsible")
    if not uid:
        return "Менеджер: не указан\n"
    try:
        from app.invoice_request import person
        n = person((client.get(f"users/{uid}").get("data") or {}).get("attributes") or {})
    except Exception:  # noqa: BLE001
        n = ""
    return f"Менеджер: {n or 'не удалось прочитать (id ' + uid + ')'}\n"


def reject_closing(conn: sqlite3.Connection, s: Any, client: Any, deal: dict[str, Any], deal_id: str, stage_id: str, reason: str,
                   notify: Any = None, *, who: str = "система", fix: str = "прикрепите рапорт во вкладку «Файлы»") -> str:
    """Закрытие не может быть принято (рапорта нет): ничего ещё не делали, поэтому только возвращаем этап и пишем менеджеру."""
    ok, stage_name, note = revert_stage(client, s, deal_id)
    number = (deal.get("attributes") or {}).get("number") or deal_id
    conn.execute("UPDATE period_closings SET status = ?, note = ? WHERE deal_id = ? AND stage_id = ?",
                 ("reverted", f"{who}: {reason}; этап {'возвращён' if ok else 'НЕ возвращён'}: {note}"[:500], str(deal_id), str(stage_id)))
    conn.commit()
    if ok:
        text = (f"⛔ Сделка №{number} возвращена на этап «{stage_name}»: {reason}.\n{manager_line(client, deal)}"
                f"{fix[:1].upper()}{fix[1:]} и снова переведите сделку на «{STAGE_NAMES.get(stage_id, stage_id)}».\n{DEAL_URL.format(deal_id)}")
    else:
        text = (f"⛔ По сделке №{number} {reason}, но вернуть этап «{stage_name}» не удалось: {note}.\n{manager_line(client, deal)}"
                f"Верните этап вручную и {fix}.\n{DEAL_URL.format(deal_id)}")
    sent = _tell_manager(conn, s, client, deal, text)
    if notify and not _same_as_owner(s, sent):
        notify(text)
    return text


def _same_as_owner(s: Any, sent: Any) -> bool:
    """Менеджер, которому только что написали, — сам получатель отчётов владельца (владелец ведёт сделки сам): копию не дублируем."""
    owner = str(getattr(s, "period_notify_user", "") or "")
    return bool(sent) and bool(owner) and str(sent) == owner


def _tell_manager(conn: sqlite3.Connection, s: Any, client: Any, deal: dict[str, Any], text: str) -> Any:
    try:
        from app.invoice_request import send_to_manager
        sent = send_to_manager(conn, s, client, deal, text)
        # 07.12.2026: раньше «не подключил MAX» и «отправлено» выглядели в журнале одинаково — никак
        logger.info("период: сообщение менеджеру по сделке %s: %s", deal.get("id") or (deal.get("attributes") or {}).get("number"),
                    "отправлено" if sent else "НЕ отправлено (нет ответственного или не подключил бота MAX)")
        return sent
    except Exception:  # noqa: BLE001
        logger.exception("период: сообщение менеджеру")
        return None


def notify_owner(s: Any, text: str) -> None:
    """Сообщение владельцу в личку MAX. Сбой отправки закрытие периода не останавливает."""
    try:
        import httpx
        from app.invoice_request import CA_BUNDLE
        if getattr(s, "max_token", "") and getattr(s, "period_notify_user", ""):
            httpx.post(f"{s.max_api.rstrip('/')}/messages", params={"user_id": s.period_notify_user}, json={"text": text},
                       headers={"Authorization": s.max_token}, timeout=20.0, verify=str(CA_BUNDLE) if CA_BUNDLE.exists() else True)
    except Exception:  # noqa: BLE001
        logger.exception("период: уведомление владельцу")


def undo_closing(conn: sqlite3.Connection, s: Any, client: Any, deal_id: str, stage_id: str) -> list[str]:
    """Откатить то, что закрытие периода уже сделало: перенос платежей, перенос долга, новую сделку, статус. Только то,
    что сделано нами (по журналу `steps`); чужие правки не трогаем. Новую сделку с уже внесёнными часами не убираем."""
    import json
    from app import payments_ui as pu
    steps = _step_get(conn, deal_id, stage_id)
    child = steps.get("child")
    out: list[str] = []
    if child and steps.get("surplus"):
        rows = conn.execute("SELECT id, note FROM pay_allocations WHERE action = 'carry' AND undone = 0 AND deal_id = ? ORDER BY id", (str(child),)).fetchall()
        moves = [json.loads(r[1]) for r in rows if r[1]]
        moves = [m for m in moves if str(m.get("from")) == str(deal_id)]
        _rollback_moves(client, deal_id, moves)
        conn.execute("UPDATE pay_allocations SET undone = 1 WHERE action = 'carry' AND deal_id = ?", (str(child),))
        conn.commit()
        out.append(f"перенос переплаты отменён ({len(moves)} платеж.)")
    if child and steps.get("debt"):
        conn.execute("UPDATE deal_adjust SET undone = 1 WHERE (deal_id = ? AND ref_deal = ?) OR (deal_id = ? AND ref_deal = ?)", (str(deal_id), str(child), str(child), str(deal_id)))
        conn.commit()
        out.append("перенос долга отменён")
    for d in ([deal_id, child] if child and (steps.get("surplus") or steps.get("debt")) else []):
        try:
            pu._recount_deal(client, d, conn)
        except Exception:  # noqa: BLE001
            logger.exception("пересчёт суммы платежей сделки %s после отката", d)
    if child:
        cd = client.get(f"deals/{child}").get("data") or {}
        if num(((cd.get("attributes") or {}).get("customs") or {}).get(F_HOURS)):
            out.append(f"⚠️ в новой сделке №{steps.get('child_number') or child} уже есть часы: не убираю, разберитесь вручную")
        else:
            try:
                client.patch(f"deals/{child}/relationships/stage", {"data": {"type": "deal-stages", "id": "121"}})     # КОРЗИНА
                conn.execute("UPDATE period_closings SET child_state = 'discarded' WHERE deal_id = ? AND stage_id = ?", (str(deal_id), str(stage_id)))
                conn.commit()
                out.append(f"новая сделка №{steps.get('child_number') or child} убрана в «КОРЗИНА»")
            except Exception as e:  # noqa: BLE001
                out.append(f"⚠️ новую сделку №{steps.get('child_number') or child} убрать не удалось ({str(e)[:60]}): уберите вручную")
    if "status" in steps:
        prev = steps.get("prev_status") or STATUS_NONE
        out.append("статус сделки возвращён" if set_status(client, deal_id, prev) else "⚠️ прежний статус не вернулся")
    return out


def helper_rejected(conn: sqlite3.Connection, s: Any, client: Any, deal_id: str, who: str, reason: str) -> str:
    """Помощник сообщил в группе, что рапорт не тот: откатываем закрытие, возвращаем этап, пишем менеджеру. Возвращает ответ для группы."""
    row = conn.execute("SELECT stage_id, status FROM period_closings WHERE deal_id = ? AND status IN ('done','shown','processing','failed') "
                       "ORDER BY created_at DESC LIMIT 1", (str(deal_id),)).fetchone()
    if not row:
        return f"Не нашёл закрытие периода по сделке {deal_id}: возможно, оно уже отменено или сделка не закрывалась через систему."
    stage_id = row[0]
    deal = read_deal(client, deal_id)
    deal["id"] = str(deal_id)
    number = (deal.get("attributes") or {}).get("number") or deal_id
    lines = undo_closing(conn, s, client, deal_id, stage_id)
    ok, stage_name, note = revert_stage(client, s, deal_id)
    conn.execute("UPDATE period_closings SET status = ?, note = ? WHERE deal_id = ? AND stage_id = ?",
                 ("reverted", f"{who}: {reason}; откат: {'; '.join(lines)}; этап {'возвращён' if ok else 'НЕ возвращён'}: {note}"[:500], str(deal_id), stage_id))
    conn.commit()
    done = "\n".join(f"• {x}" for x in lines)
    if ok:
        manager = (f"⛔ Помощник ({who}) сообщил по сделке №{number}: {reason}.\n{manager_line(client, deal)}Сделка возвращена на этап «{stage_name}»."
                   + (f"\nОтменено:\n{done}" if done else "") +
                   f"\nПрикрепите правильный рапорт и снова переведите сделку на «{STAGE_NAMES.get(stage_id, stage_id)}».\n{DEAL_URL.format(deal_id)}")
        group = f"✅ Принято: сделка №{number} возвращена на этап «{stage_name}», менеджер уведомлён." + (f"\nОтменено:\n{done}" if done else "")
    else:
        manager = (f"⛔ Помощник ({who}) сообщил по сделке №{number}: {reason}. Вернуть этап «{stage_name}» не удалось: {note}.\n{manager_line(client, deal)}"
                   + (f"Отменено:\n{done}\n" if done else "") + f"Верните этап вручную.\n{DEAL_URL.format(deal_id)}")
        group = f"⚠️ Сделка №{number}: этап вернуть не удалось ({note}). Менеджер и владелец уведомлены."
    sent = _tell_manager(conn, s, client, deal, manager)
    if not _same_as_owner(s, sent):
        notify_owner(s, manager)
    return group
