"""Сделки на перевозку (трал) по полям основной сделки (решения владельца 25.11.2026).

В основной сделке менеджер ставит «Нужна доставка? = Да», «Кол-во рейсов» (1–4) и «Цена рейса». При нажатии
«Запросить Счет» (вебхук запроса счёта) на каждый рейс создаётся своя сделка: тип транспорта — то, что менеджер выбрал в «чем везем?» (Трал или Эвакуатор), тот же клиент,
адрес объекта, «Ставка З» = цена рейса, «кол-во ед» = 1, «ед» = Рейс, форма оплаты З и ИНН З — как в основной,
тот же ответственный и соисполнители, в комментарии — ссылка на основную сделку.

Защита от дублей: строка в `freight_deals` на пару (основная сделка, номер рейса) — второе нажатие кнопки ничего не создаёт.
POST, создающий сделку, не повторяем: таймаут — это «неизвестно», запись `creating` ставим ДО отправки; если процесс
упал посреди создания, повторно эту пару не создаём, а сообщаем помощнику, что нужна ручная проверка.

Дат начала и окончания в новых сделках нет: владелец их не выбрал для переноса.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("freight_deals")
TYPE_IDS = {"Трал": "77", "Эвакуатор": "83"}   # справочник transport-types; значения поля «чем везем?» (custom-30793)
SCHEMA = """
CREATE TABLE IF NOT EXISTS freight_deals (
    parent_deal_id TEXT NOT NULL,
    trip_no INTEGER NOT NULL,
    child_deal_id TEXT,
    child_number TEXT,
    status TEXT NOT NULL,            -- creating | created | failed
    error TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (parent_deal_id, trip_no)
);
"""


def _first(v: Any) -> Any:
    return v[0] if isinstance(v, list) and v else v


def freight_plan(customs: dict[str, Any]) -> tuple[int, float | None, str, str]:
    """(число рейсов, цена рейса, чем везём, причина отказа). Рейсов 0 — сделки не нужны («чем везем?» пусто)
    или данных не хватает (тогда причина непустая)."""
    kind = str(_first(customs.get("custom-30793")) or "").strip()
    if kind not in TYPE_IDS:
        return 0, None, "", ""
    try:
        trips = int(str(_first(customs.get("custom-30796")) or "").strip())
    except ValueError:
        return 0, None, kind, "не указано количество рейсов"
    try:
        price = float(customs.get("custom-30795"))
    except (TypeError, ValueError):
        return 0, None, kind, "не указана цена рейса"
    if not 1 <= trips <= 4 or price <= 0:
        return 0, None, kind, "некорректное количество рейсов или цена рейса"
    return trips, price, kind, ""


def child_payload(parent: dict[str, Any], parent_id: str, trip: int, trips: int, price: float, kind: str, deal_url: str,
                  company_id: str | None, contact_id: str | None, responsible_id: str | None, source_id: str | None) -> dict[str, Any]:
    pa = parent.get("attributes") or {}
    cu = pa.get("customs") or {}
    customs: dict[str, Any] = {
        "custom-83": price,                       # Ставка З
        "custom-27801": 1,                        # кол-во ед
        "custom-27802": ["Рейс"],                 # ед
        "custom-26751": f"Перевозка к сделке №{pa.get('number') or parent_id}, рейс {trip} из {trips}. {deal_url}",
    }
    for key in ("custom-77", "custom-11914", "custom-16356"):    # адрес, форма оплаты З, ИНН З
        if cu.get(key) not in (None, "", []):
            customs[key] = cu[key]
    rel: dict[str, Any] = {"transport-type": {"data": {"type": "transport-types", "id": TYPE_IDS[kind]}}}
    for name, typ, rid in (("company", "companies", company_id), ("contact", "contacts", contact_id),
                           ("responsible", "users", responsible_id), ("source", "sources", source_id)):
        if rid:
            rel[name] = {"data": {"type": typ, "id": str(rid)}}
    return {"data": {"type": "deals", "attributes": {"customs": customs}, "relationships": rel}}


def _child_id(conn: sqlite3.Connection, parent_id: str, trip: int) -> str:
    r = conn.execute("SELECT child_deal_id FROM freight_deals WHERE parent_deal_id = ? AND trip_no = ?", (parent_id, trip)).fetchone()
    return str(r[0]) if r and r[0] else ""


def _claim(conn: sqlite3.Connection, parent_id: str, trip: int) -> bool:
    """Занять рейс атомарно: PRIMARY KEY не даст двум одновременным вебхукам создать две сделки на один рейс.
    Старую строку «не удалось» (отказ 4xx — безопасно повторить) перед этим убираем."""
    try:
        conn.execute("DELETE FROM freight_deals WHERE parent_deal_id = ? AND trip_no = ? AND status = 'failed'", (parent_id, trip))
        conn.execute("INSERT INTO freight_deals VALUES (?, ?, NULL, NULL, 'creating', NULL, ?)",
                     (parent_id, trip, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def archive(conn: sqlite3.Connection, parent_id: str, request_id: Any) -> int:
    """Запрос счёта по сделке выполнен и поля очищены: его рейсы переходят в архив (ключ сделка#запрос), чтобы следующий
    счёт по той же сделке создал СВОИ сделки на перевозку, а не принял старые за свои."""
    conn.executescript(SCHEMA)
    cur = conn.execute("UPDATE freight_deals SET parent_deal_id = ? WHERE parent_deal_id = ?", (f"{parent_id}#{request_id}", parent_id))
    conn.commit()
    return cur.rowcount


def ensure_deals(conn: sqlite3.Connection, client: Any, parent: dict[str, Any], parent_id: str, deal_url: str,
                 *, create: bool) -> tuple[list[str], str]:
    """Создать недостающие сделки на перевозку. Возвращает (номера сделок в виде строк для сообщения, пояснение)."""
    conn.executescript(SCHEMA)
    trips, price, kind, why = freight_plan((parent.get("attributes") or {}).get("customs") or {})
    if trips == 0:
        return [], (f"сделки на перевозку не созданы: {why}" if why else "")
    rels = parent.get("relationships") or {}
    rid = lambda k: (((rels.get(k) or {}).get("data")) or {}).get("id")   # noqa: E731
    out: list[str] = []   # номера созданных сделок
    notes: list[str] = []
    for trip in range(1, trips + 1):
        row = conn.execute("SELECT child_number, status, error FROM freight_deals WHERE parent_deal_id = ? AND trip_no = ?",
                           (parent_id, trip)).fetchone()
        if row and row[1] == "created":
            ok, why_dead = alive(client, _child_id(conn, parent_id, trip))
            if ok:
                out.append(str(row[0] or "?"))
                continue
            logger.info("перевозка: сделка %s по рейсу %s %s — создаю заново", row[0], trip, why_dead)
            conn.execute("DELETE FROM freight_deals WHERE parent_deal_id = ? AND trip_no = ?", (parent_id, trip))
            conn.commit()
            row = None
        if row and row[1] == "failed" and not str(row[2] or "").startswith("Client error"):
            # сеть/таймаут: сделка могла создаться — вслепую не повторяем (отказ 4xx — безопасно повторить)
            notes.append(f"рейс {trip}: прошлая попытка закончилась неопределённо, проверьте сделки вручную")
            continue
        if row and row[1] == "creating":
            notes.append(f"рейс {trip}: прошлое создание не завершилось, проверьте вручную")
            continue
        if not create:     # сухой режим ничего не записывает: потом при включении сделки создадутся
            notes.append(f"рейс {trip}: сухой режим, сделка не создана")
            continue
        if not _claim(conn, parent_id, trip):
            notes.append(f"рейс {trip}: сделка уже создаётся другим запросом, подождите минуту и нажмите кнопку ещё раз")
            continue
        try:
            body = child_payload(parent, parent_id, trip, trips, price or 0, kind, deal_url, rid("company"), rid("contact"),
                                 rid("responsible"), rid("source"))
            made = client.post("deals", body)["data"]
            child_id = str(made["id"])
            number = str((made.get("attributes") or {}).get("number") or child_id)
            conn.execute("UPDATE freight_deals SET child_deal_id = ?, child_number = ?, status = 'created' "
                         "WHERE parent_deal_id = ? AND trip_no = ?", (child_id, number, parent_id, trip))
            conn.commit()
            out.append(number)
            _copy_performers(client, parent_id, child_id)
        except Exception as e:  # noqa: BLE001 — не повторяем создание вслепую
            conn.execute("UPDATE freight_deals SET status = 'failed', error = ? WHERE parent_deal_id = ? AND trip_no = ?",
                         (str(e)[:300], parent_id, trip))
            conn.commit()
            notes.append(f"рейс {trip}: сделку создать не удалось ({str(e)[:80]})")
            logger.warning("перевозка: сделка %s рейс %s не создана: %s", parent_id, trip, e)
    return out, "; ".join(notes)


def alive(client: Any, deal_id: str) -> tuple[bool, str]:
    """Сделка есть в CRM и не отброшена/не в архиве. Возвращает (жива, причина)."""
    try:
        a = (client.get(f"deals/{deal_id}").get("data") or {}).get("attributes") or {}
    except Exception as e:  # noqa: BLE001
        return (False, "нет в CRM") if "404" in str(e) else (True, "")   # сеть/лимит — не считаем удалённой
    if a.get("discarded-at"):
        return False, "отброшена"
    if a.get("archived-at"):
        return False, "в архиве"
    return True, ""


def _copy_performers(client: Any, parent_id: str, child_id: str) -> None:
    try:
        for p in client.get(f"deals/{parent_id}/performers").get("data") or []:
            client.post(f"deals/{child_id}/relationships/performers", {"data": [{"type": p["type"], "id": str(p["id"])}]})
    except Exception as e:  # noqa: BLE001
        logger.info("перевозка: соисполнителей в сделку %s не перенёс (%s)", child_id, e)


def verify_created(conn: sqlite3.Connection, client: Any, parent: dict[str, Any], parent_id: str) -> tuple[bool, list[str]]:
    """После создания перечитываем каждую сделку из CRM: она есть, тип транспорта и «Ставка З» те, что нужны,
    в комментарии ссылка на основную сделку. Запрос счёта уходит только если проверка прошла."""
    conn.executescript(SCHEMA)
    trips, price, kind, _ = freight_plan((parent.get("attributes") or {}).get("customs") or {})
    if trips == 0:
        return True, []
    problems: list[str] = []
    for trip in range(1, trips + 1):
        row = conn.execute("SELECT child_deal_id, child_number, status FROM freight_deals WHERE parent_deal_id = ? AND trip_no = ?",
                           (parent_id, trip)).fetchone()
        if not row or row[2] != "created" or not row[0]:
            problems.append(f"рейс {trip}: сделка не создана")
            continue
        try:
            d = client.get(f"deals/{row[0]}", include="transport-type")
        except Exception as e:  # noqa: BLE001
            problems.append(f"рейс {trip}: сделку №{row[1]} не удалось прочитать из CRM ({str(e)[:60]})")
            continue
        a = (d.get("data") or {}).get("attributes") or {}
        if a.get("discarded-at") or a.get("archived-at"):
            problems.append(f"сделка №{row[1]} отброшена или в архиве")
            continue
        cu = a.get("customs") or {}
        tt = (((d.get("data") or {}).get("relationships") or {}).get("transport-type") or {}).get("data") or {}
        if str(tt.get("id")) != TYPE_IDS[kind]:
            problems.append(f"сделка №{row[1]}: тип транспорта не «{kind}»")
        try:
            if abs(float(cu.get("custom-83")) - float(price)) > 0.01:
                problems.append(f"сделка №{row[1]}: «Ставка З» не равна цене рейса")
        except (TypeError, ValueError):
            problems.append(f"сделка №{row[1]}: «Ставка З» пуста")
    return not problems, problems


def delivery_block(parent: dict[str, Any], numbers: list[str]) -> list[str]:
    """Отдельный блок «Доставка» в запросе счёта: чем везём, рейсы, цена, номера сделок на перевозку."""
    trips, price, kind, why = freight_plan((parent.get("attributes") or {}).get("customs") or {})
    if trips == 0:
        return [f"⚠️ Доставка: {why}"] if why else []
    return ["", "🚚 Доставка (отдельно от основной услуги)", f"Чем везем: {kind}", f"Кол-во рейсов: {trips}",
            f"Цена рейса: {price:g}", "Сделки на перевозку: " + ", ".join(f"№{n}" for n in numbers)]
