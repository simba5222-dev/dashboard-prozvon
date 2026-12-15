"""Запрос УПД: кнопка «Запросить УПД» в сделке → помощнику в группе MAX с данными и файлом рапорта (25.11.2026).

После работы техники менеджер загружает рапорт во вкладку «Файлы» сделки и нажимает кнопку. Сценарий CRM
вызывает вебхук `/api/synergy-upd-request-hook`: берём номер сделки, всё остальное перечитываем из CRM, скачиваем рапорт
и отправляем в группу «Счета менеджеров» сообщением с файлом. Помощник отвечает на него файлом УПД, дальше работает
`invoice_max` (проверка покупателя, запись номера и даты реализации в сделку, личное сообщение менеджеру).

Если рапорта во вкладке «Файлы» нет, помощнику ничего не уходит, а менеджера просим его загрузить.
Рапорт выбираем так: единственный файл; если файлов несколько — тот, у которого в названии «рапорт» (последний).
Часы берём из «Часы З» (решение владельца 25.11.2026).
"""
from __future__ import annotations

import re
import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from app.deal_company_sync import extract_deal_id
from app.invoice_request import (DEAL_URL, claim_webhook, connect, field, person, plain, recent_duplicate,
                                 release_webhook, transport_name)

logger = logging.getLogger("upd_request")


def ru_date(iso: Any) -> str:
    s = str(iso or "")[:10]
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}" if len(s) == 10 and s[4] == "-" else ""


def pick_report(docs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Рапорт среди документов сделки: файл с «рапорт» в имени, иначе самый свежий из любых файлов
    (решение владельца 08.12: имя не обязано быть «рапорт», пока проверяем только наличие файла)."""
    files = [d for d in docs if (d.get("attributes") or {}).get("download-link")]
    if not files:
        return None
    named = [d for d in files if "рапорт" in str((d["attributes"].get("name") or "")).lower()]
    pool = named or files
    return max(pool, key=lambda d: d["attributes"].get("created-at") or "")


def monitoring_days(customs: dict[str, Any]) -> list:
    """Дни, записанные в «Мониторинге» сделки (слоты custom-478…508, строка «ДД.ММ.ГГГГ / часы З / часы И»), по возрастанию."""
    from app.narabotka_report import _entry_dates
    return sorted(_entry_dates(customs or {}))


def build_text(deal: dict[str, Any], deal_id: str, *, client_name: str, inn: str, transports: list[str], performer: str,
               managers: list[str]) -> str:
    a = deal.get("attributes") or {}
    cu = a.get("customs") or {}
    body = plain(a.get("description") or "")
    days = monitoring_days(cu)
    if days:     # решение владельца 15.12.2026: период работ в УПД — по «Мониторингу» (первый и последний записанный день)
        start, end = days[0].strftime("%d.%m.%Y"), days[-1].strftime("%d.%m.%Y")
        period = start if start == end else f"{start} – {end}"
    else:
        start, end = ru_date(cu.get("custom-11912")), ru_date(cu.get("custom-11913"))
        period = (start if start == end or not end else f"{start} – {end}") + " (из полей сделки: «Мониторинг» не заполнен)"
    try:
        hours = f"{float(cu.get('custom-11379')):g}"
    except (TypeError, ValueError):
        hours = str(cu.get("custom-11379") or "")
    price = str(cu.get("custom-83") or "")      # только «Ставка З» сделки (решение владельца 11.12.2026)
    try:
        total = float(cu.get("custom-11379")) * float(cu.get("custom-83"))
        upd_total = (f"{total:,.2f}".replace(",", " ").replace(".", ",")[:-3] if abs(total - round(total)) < 0.005
                     else f"{total:,.2f}".replace(",", " ").replace(".", ",")) + " ₽"
    except (TypeError, ValueError):
        upd_total = ""
    lines = [f"📄 Запрос УПД по сделке №{a.get('number') or deal_id}",
             f"Клиент: {client_name or 'Клиент не указан'}" + (f" ИНН : {inn}" if inn else ""),
             "Транспорт: " + ("; ".join(transports) if transports else "не указан"),
             f"Исполнитель: {performer or 'не указан'}",
             f"Адрес объекта: {str(cu.get('custom-77') or '').strip() or field(body, 'Адрес объекта')}",
             f"Период работ: {period}",
             f"Часы З: {hours}",
             f"Ц наша: {price}",
             *([f"Сумма УПД: {upd_total} (Часы З × Ставка З)"] if upd_total else []),
             DEAL_URL.format(deal_id),
             "Менеджер(ы): " + (", ".join(managers) if managers else "не указан"),
             "Рапорт — файл в этом сообщении. Ответьте на него файлом УПД."]
    return "\n".join(lines)


MAX_REPORT_BYTES = 30 * 1024 * 1024


def no_report_reason(docs: list[dict[str, Any]]) -> str:
    """Почему рапорт не выбран: файлов нет совсем, или файлы есть, но неясно, какой из них рапорт."""
    files = [d for d in docs if (d.get("attributes") or {}).get("download-link")]
    if not files:
        return "во вкладке «Файлы» нет файлов"
    return "во вкладке «Файлы» нет файлов"


def fetch_report(url: str) -> bytes:
    """Скачать рапорт и убедиться, что это файл, а не страница ошибки: иначе помощнику ушла бы «пустышка»."""
    r = httpx.get(url, timeout=120.0, follow_redirects=True)
    r.raise_for_status()
    blob = r.content
    if not blob:
        raise RuntimeError("CRM отдала пустой файл рапорта")
    if len(blob) > MAX_REPORT_BYTES:
        raise RuntimeError(f"файл рапорта слишком большой ({len(blob) // 1024 // 1024} МБ)")
    if "text/html" in (r.headers.get("content-type") or "").lower() or blob[:15].lstrip().lower().startswith((b"<!doctype", b"<html")):
        raise RuntimeError("вместо рапорта CRM отдала веб-страницу (ссылка устарела или нужен вход)")
    return blob


def handle_webhook_sync(payload: dict) -> None:
    from app.config import get_settings

    deal_id = extract_deal_id(payload)
    if not deal_id:
        logger.warning("запрос УПД: в теле нет номера сделки: %.300s", payload)
        return
    s = get_settings()
    conn = connect(s.db_path)
    if not claim_webhook(conn, "upd", deal_id):
        logger.info("запрос УПД: сделка %s уже обрабатывается — второй вызов вебхука пропущен", deal_id)
        return
    try:
        _handle_locked(deal_id, s, conn)
    finally:
        release_webhook(conn, "upd", deal_id)


def _handle_locked(deal_id: str, s: Any, conn: Any) -> None:
    from app.collector import SynergyClient
    from app.invoice_max import Max, short

    if recent_duplicate(conn, deal_id, "upd"):
        logger.info("запрос УПД: сделка %s уже запрошена недавно — повтор не шлём", deal_id)
        return
    cl = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                       min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)
    deal = cl.get(f"deals/{deal_id}", include="responsible").get("data") or {}
    cu = (deal.get("attributes") or {}).get("customs") or {}

    managers: list[str] = []

    def add_user(uid: Any) -> None:
        try:
            n = person((cl.get(f"users/{uid}").get("data") or {}).get("attributes") or {})
            if n and n not in managers:
                managers.append(n)
        except Exception as e:  # noqa: BLE001
            logger.info("запрос УПД: сотрудник %s не прочитан (%s)", uid, e)

    resp = (((deal.get("relationships") or {}).get("responsible") or {}).get("data") or {}).get("id")
    if resp:
        add_user(resp)
    try:
        for p in cl.get(f"deals/{deal_id}/performers").get("data") or []:
            if p.get("type") == "users":
                add_user(p.get("id"))
    except Exception:  # noqa: BLE001
        logger.info("запрос УПД: соисполнители сделки %s не прочитаны", deal_id)
    client_name = inn = ""
    try:
        cs = cl.get(f"deals/{deal_id}/companies").get("data") or []
        if cs:
            ca = cs[0].get("attributes") or {}
            client_name, inn = str(ca.get("name") or "").strip(), str(ca.get("inn") or "").strip()
    except Exception:  # noqa: BLE001
        logger.info("запрос УПД: компания сделки %s не прочитана", deal_id)
    inn = inn or field(plain((deal.get("attributes") or {}).get("description") or ""), "ИНН З")      # ИНН компании сделки важнее описания (там снимок старой заявки)
    transports: list[str] = []
    phone = ""
    try:
        trs = cl.get(f"deals/{deal_id}/transports", include="transport-type")
        types = {i["id"]: (i.get("attributes") or {}).get("name") for i in trs.get("included") or []
                 if i.get("type") == "transport-types"}
        for tr in trs.get("data") or []:
            n = transport_name(tr, types)
            if n:
                transports.append(n)
            phone = phone or str(((tr.get("attributes") or {}).get("customs") or {}).get("custom-29545") or "")
    except Exception:  # noqa: BLE001
        logger.info("запрос УПД: транспорт сделки %s не прочитан", deal_id)
    performer = ""
    try:
        if cu.get("custom-98"):
            pa = (cl.get(f"companies/{cu['custom-98']}").get("data") or {}).get("attributes") or {}
            performer = f"{pa.get('name') or ''} ИНН : {pa.get('inn') or cu.get('custom-16357') or ''}".strip()
    except Exception:  # noqa: BLE001
        logger.info("запрос УПД: исполнитель сделки %s не прочитан", deal_id)
    exec_inn = re.sub(r"\D", "", str(cu.get("custom-16357") or ""))      # «ИНН И» в сделке: компания исполнителя может быть не привязана (custom-98 пуст), а ИНН вписан
    if not performer and exec_inn:
        name = ""
        try:
            for c in cl.get("companies", per_page=5, **{"filter[inn]": exec_inn}).get("data") or []:
                ca = c.get("attributes") or {}
                if re.sub(r"\D", "", str(ca.get("inn") or "")) == exec_inn and ca.get("name"):
                    name = str(ca["name"]).strip()
                    break
        except Exception:  # noqa: BLE001
            logger.info("запрос УПД: компания исполнителя по ИНН %s не найдена", exec_inn)
        performer = f"{name} ИНН : {exec_inn}".strip()
    if not performer and phone:
        performer = f"компания не указана, телефон на транспорте {phone}"
    text = build_text(deal, deal_id, client_name=client_name, inn=inn, transports=transports, performer=performer,
                      managers=managers)

    docs = cl.get(f"deals/{deal_id}/documents").get("data") or []
    report = pick_report(docs)
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute("INSERT INTO invoice_requests (deal_id, created_at, status, text, kind) VALUES (?, ?, 'new', ?, 'upd')",
                       (deal_id, now, text))
    conn.commit()
    row = cur.lastrowid
    mx = Max(s.max_token, s.max_api) if (s.invoice_max_send and s.max_token and s.invoice_chat_id) else None
    if report is None:
        note = (f"⚠️ Запрос УПД по сделке №{(deal.get('attributes') or {}).get('number') or deal_id} не отправлен помощнику: "
                f"{no_report_reason(docs)}. Загрузите рапорт и нажмите кнопку ещё раз. "
                f"Менеджер: {', '.join(managers) or 'не указан'}")
        conn.execute("UPDATE invoice_requests SET status = 'noreport', error = ? WHERE id = ?", (note, row))
        conn.commit()
        if mx:
            mx.send(chat_id=s.invoice_chat_id, text=note)
        logger.info("запрос УПД: сделка %s — рапорта нет", deal_id)
        return
    if mx is None:
        conn.execute("UPDATE invoice_requests SET status = 'dry' WHERE id = ?", (row,))
        conn.commit()
        logger.info("запрос УПД: сделка %s записана без отправки", deal_id)
        return
    try:
        ra = report["attributes"]
        blob = fetch_report(ra["download-link"])
        token = mx.upload_file(ra.get("name") or "рапорт.pdf", blob)
        from app.invoice_max import report_keyboard
        sent = mx.send_file(token, chat_id=s.invoice_chat_id, text=text, extra=report_keyboard(deal_id))
        mid = str(((sent.get("message") or {}).get("body") or {}).get("mid") or "")
        conn.execute("UPDATE invoice_requests SET status = 'sent', max_mid = ? WHERE id = ?", (mid, row))
        logger.info("запрос УПД: сделка %s отправлена в MAX (%s)", deal_id, mid)
    except Exception as e:  # noqa: BLE001
        conn.execute("UPDATE invoice_requests SET status = 'failed', error = ? WHERE id = ?", (str(e)[:500], row))
        logger.warning("запрос УПД: сделка %s — отправка не удалась (%s)", deal_id, e)
    conn.commit()
