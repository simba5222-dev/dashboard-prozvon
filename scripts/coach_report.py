#!/usr/bin/env python
"""Тренерский отчёт по Ткачевину, Никитину и Кудрину: разбор каждого звонка и сводка дня для руководителя.

    sudo -u claude .venv/bin/python scripts/coach_report.py --date 2026-11-17            пробный прогон, печатает сводку
    sudo -u claude .venv/bin/python scripts/coach_report.py --date 2026-11-17 --apply    и отправляет в Telegram «Сторож звонков»
    sudo -u claude .venv/bin/python scripts/coach_report.py --days 7 --no-summary        только разобрать звонки за неделю
    ... --login никитин --redo                                                            пересчитать (платно)

Дата по умолчанию — вчера. Звонок разбирается один раз (таблица `coach_calls`), повторный запуск ничего не стоит.
Берём разговоры от 20 секунд с готовой расшифровкой; что без расшифровки — в сводке считается отдельной строкой.
Движок — Claude (`anthropic_model`), ключ — `ANTHROPIC_API_KEY` в `.env`, поэтому запускать под `claude`.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from app import coach  # noqa: E402
from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import connect  # noqa: E402

logger = logging.getLogger(__name__)
LOGINS = ("ткачевин", "никитин", "кудрин")
BASE_URL = "https://72-56-25-105.nip.io/dashboard"   # за логином и паролем дашборда
MIN_TALK_SEC = 20
TZ_HOURS = 3   # started_at в базе — UTC, отчёт по Москве (settings.timezone_offset_hours)


def send_telegram(token: str, chat_id: int, text: str) -> None:
    for i in range(0, len(text), 3900):   # лимит Telegram — 4096 знаков
        httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                   data={"chat_id": chat_id, "text": text[i:i + 3900], "disable_web_page_preview": "true"}, timeout=15).raise_for_status()


def day_calls(conn, login: str, day: str) -> list[dict]:
    rows = conn.execute(
        """SELECT k.uid, k.started_at, k.duration_sec, k.client_phone, t.text
           FROM calls k LEFT JOIN transcripts t ON t.call_uid = k.uid
           WHERE k.vats_login=? AND k.local_date=? AND k.direction='out'
             AND NOT (length(k.uid)<12 AND EXISTS (SELECT 1 FROM calls b WHERE b.vats_login=k.vats_login AND b.direction=k.direction
                 AND b.local_date=k.local_date AND length(b.uid)>=12 AND b.duration_sec=k.duration_sec
                 AND substr(replace(b.client_phone,'+',''),-10)=substr(replace(k.client_phone,'+',''),-10)))
           ORDER BY k.started_at""", (login, day)).fetchall()
    return [dict(uid=r[0], when=(datetime.fromisoformat(str(r[1])) + timedelta(hours=TZ_HOURS)).strftime("%H:%M"), dur=int(r[2] or 0), phone=r[3] or "", text=r[4]) for r in rows]


def pretty_phone(raw: str) -> str:
    d = re.sub(r"\D", "", raw or "")[-10:]
    return f"+7 {d[:3]} {d[3:6]}-{d[6:8]}-{d[8:]}" if len(d) == 10 else (raw or "без номера")


F_COMMENT = "custom-29080"   # «Комментарий последнего звонка» — менеджер пишет «ДД.ММ.ГГ текст», записи через « / »
F_STATE = "custom-29668"     # «звонок состоялся»: Говроил / Привет, пока / Не состоялся
F_ASKED = "custom-29842"     # «что спрашивал»
F_LIVE = "custom-29885"      # «Живая заявка»
F_KP = "custom-30233"        # «Отправлено КП»


def crm_contact(client, phone: str):
    try:
        return co.find_contact(client, phone)
    except Exception:  # noqa: BLE001 — карточка не должна ронять отчёт
        return None


def crm_name(contact) -> str:
    """Имя клиента из карточки Synergy; нет карточки или имени — «без имени»."""
    a = (contact or {}).get("attributes") or {}
    name = " ".join(x for x in (a.get("first-name"), a.get("last-name")) if x).strip()
    return name if name and "неизвестн" not in name.lower() else "без имени"


def day_entry(comment: str, day: str) -> str:
    """Запись менеджера за конкретный день из поля «Комментарий последнего звонка»."""
    y, m, d = day.split("-")
    for part in re.split(r"\s*/\s*(?=\d{2}\.\d{2}\.\d{2})|\n", str(comment or "")):
        if part.strip().startswith((f"{d}.{m}.{y[2:]}", f"{d}.{m}.{y}")):
            return part.strip()
    return ""


def crm_record(contact, day: str) -> dict | None:
    """Что менеджер сам записал в карточке клиента про звонок дня; None — карточки нет."""
    if not contact:
        return None
    cu = (contact.get("attributes") or {}).get("customs") or {}
    one = lambda v: (v[0] if isinstance(v, list) and v else v) or ""
    return {"comment": day_entry(cu.get(F_COMMENT), day), "last_comment": str(cu.get(F_COMMENT) or "")[:300],
            "state": str(one(cu.get(F_STATE))), "asked": str(one(cu.get(F_ASKED))),
            "live": str(one(cu.get(F_LIVE))), "kp": str(one(cu.get(F_KP)))}


def name_calls(body: str, rows: list[dict]) -> tuple[str, list[int]]:
    """Заменить «№N» на «Имя (телефон)»; первое упоминание звонка в каждом разделе — со ссылкой на запись."""
    used: list[int] = []
    seen: set[int] = set()

    def sub(m: re.Match) -> str:
        n = int(m.group(1))
        if not 1 <= n <= len(rows):
            return m.group(0)
        r = rows[n - 1]
        if n not in used:
            used.append(n)
        out = f"{r['name']} ({pretty_phone(r['phone'])})"
        if n not in seen:
            seen.add(n)
            out += f" {BASE_URL}/call/{r['uid']}"
        return out

    parts, cur = [], []
    for line in body.split("\n"):
        if re.match(r"^\s*\d+\.\s", line):   # новый раздел — ссылки показываем заново
            seen.clear()
        parts.append(re.sub(r"№\s*(\d+)", sub, line))
    return "\n".join(parts), sorted(used)


def save_with_retry(conn, sql: str, args: tuple, tries: int = 12) -> None:
    """Запись с повтором: 02.12.2026 разбор упал на «database is locked» после 30 секунд ожидания — оплаченный ответ модели пропал, отчёт не собрался.
    Ждём до ~6 минут (паузы 2, 4, 8, 16, 30… секунд); на любой другой ошибке падаем сразу."""
    import sqlite3
    import time
    for i in range(tries):
        try:
            conn.execute(sql, args)
            conn.commit()
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or i == tries - 1:
                raise
            logger.warning("база занята, повтор записи через %s с (%s из %s)", min(30, 2 ** (i + 1)), i + 1, tries)
            time.sleep(min(30, 2 ** (i + 1)))


def process(conn, settings, login: str, dept: str, day: str, *, redo: bool, summary: bool) -> str | None:
    calls = day_calls(conn, login, day)
    talk = [c for c in calls if c["dur"] >= MIN_TALK_SEC]
    with_text = [c for c in talk if c["text"]]
    done = {r[0]: json.loads(r[1]) for r in conn.execute(
        "SELECT call_uid, result_json FROM coach_calls WHERE vats_login=? AND local_date=?", (login, day))}
    new = 0
    for c in with_text:
        if c["uid"] in done and not redo:
            continue
        res = coach.assess_call(c["text"], dict(c, date=day), dept, api_key=settings.anthropic_api_key, model=settings.anthropic_model)
        if res is None:
            logger.warning("%s: нет ответа по звонку %s", login, c["uid"])
            continue
        save_with_retry(conn, "INSERT OR REPLACE INTO coach_calls VALUES (?,?,?,?,?,?)",
                        (c["uid"], login, day, json.dumps(res, ensure_ascii=False), settings.anthropic_model, coach.now()))
        done[c["uid"]] = res
        new += 1
    print(f"{login} {day}: звонков {len(calls)}, разговоров ≥{MIN_TALK_SEC}с {len(talk)}, с расшифровкой {len(with_text)}, разобрано заново {new}")
    if not summary:
        return None
    rows = [dict(c, a=done[c["uid"]]) for c in with_text if c["uid"] in done and done[c["uid"]].get("relevant")]
    skills: dict[str, list[int]] = {}
    for r in rows:
        for k, v in (r["a"].get("skills") or {}).items():
            if v is not None:
                skills.setdefault(k, []).append(v)
    stats = {"all": len(calls), "talk": len(talk), "with_text": len(with_text), "relevant": len(rows),
             "minutes": round(sum(c["dur"] for c in talk) / 60),
             "skill_avg": {k: round(sum(v) / len(v), 2) for k, v in skills.items() if v}}
    if dept == "прозвон":
        client = co.SynergyClient(base_url=settings.synergy_url, token=settings.synergy_api_token)
        for r in rows:
            ct = crm_contact(client, r["phone"])
            r["name"], r["crm"] = crm_name(ct), crm_record(ct, day)
        phones: dict[str, int] = {}
        for c in calls:
            k = re.sub(r"\D", "", c["phone"])[-10:]
            if k:
                phones[k] = phones.get(k, 0) + 1
        orders = conn.execute("SELECT COUNT(DISTINCT o.order_id) FROM call_orders o JOIN calls k ON k.uid=o.call_uid "
                              "WHERE k.vats_login=? AND k.local_date=?", (login, day)).fetchone()[0]
        stats["extra"] = {
            "клиентов, которым звонили": len(phones),
            "номеров, набранных 2 раза и больше за день": sum(1 for v in phones.values() if v > 1),
            "заявок заведено по звонкам дня": orders,
            "разговоров с новой потребностью": sum(1 for r in rows if r["a"].get("new_need")),
            "разговоров, где узнали объекты": sum(1 for r in rows if r["a"].get("objects")),
            "разговоров с датой следующего контакта": sum(1 for r in rows if r["a"].get("next_contact")),
            "разговоров, где руководителя стоило подключить": sum(1 for r in rows if r["a"].get("needs_owner")),
            "разговоров с записью менеджера в CRM за день": sum(1 for r in rows if (r.get("crm") or {}).get("comment")),
            "из них запись «не требуется» при том, что в разговоре были объекты или потребность": sum(
                1 for r in rows if "не требу" in ((r.get("crm") or {}).get("comment") or "").lower()
                and (r["a"].get("objects") or r["a"].get("new_need"))),
        }
    if dept != "прозвон":
        for r in rows:
            r["name"], r["crm"] = "клиент", None
    if not rows:
        return f"{login} {day}: разговоров по делу нет (звонков {len(calls)}, от 20 с — {len(talk)})."
    body = coach.day_summary(rows, stats, dept, api_key=settings.anthropic_api_key, model=settings.anthropic_model)
    header = (f"{conn.execute('SELECT display_name FROM managers WHERE vats_login=?', (login,)).fetchone()[0]} — {day}\n"
              f"Звонков {stats['all']}, разговоров от 20 с: {stats['talk']} ({stats['minutes']} мин), "
              f"разобрано по делу: {stats['relevant']}"
              + (f", без расшифровки: {stats['talk'] - stats['with_text']}" if stats['talk'] > stats['with_text'] else "")
              + ("".join(f"\n{k}: {v}" for k, v in stats.get("extra", {}).items())) + "\n\n")
    # вместо «№N» — имя из CRM, телефон и ссылка: страница звонка = запись и расшифровка целиком
    body, named = name_calls(body, rows)
    links = "\n".join(f"{rows[n-1]['name']} · {rows[n-1]['when']} · {rows[n-1]['dur']} с · {pretty_phone(rows[n-1]['phone'])}\n{BASE_URL}/call/{rows[n-1]['uid']}" for n in named)
    text = header + body + ("\n\nВсе упомянутые звонки (запись и расшифровка):\n" + links if links else "")
    save_with_retry(conn, "INSERT OR REPLACE INTO coach_reports VALUES (?,?,?,?,?)",
                    (login, day, text, json.dumps(stats, ensure_ascii=False), coach.now()))
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="день, ГГГГ-ММ-ДД (по умолчанию вчера)")
    ap.add_argument("--days", type=int, default=0, help="разобрать N последних дней подряд, включая вчера")
    ap.add_argument("--login", action="append", help="логин менеджера (по умолчанию оба)")
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--no-summary", action="store_true")
    ap.add_argument("--apply", action="store_true", help="отправить сводки в Telegram")
    a = ap.parse_args()
    logging.basicConfig(level="INFO", format="%(levelname)s %(message)s")
    settings = get_settings()
    if not settings.anthropic_api_key:
        print("нет ANTHROPIC_API_KEY — запускать под claude")
        return 2
    conn = connect(settings.db_path)
    coach.ensure_tables(conn)
    yesterday = date.today() - timedelta(days=1)
    days = [a.date] if a.date else [str(yesterday - timedelta(days=i)) for i in reversed(range(max(a.days, 1)))]
    sent = 0
    for day in days:
        for login in (a.login or default_logins(conn)):
            dept = conn.execute("SELECT dept FROM managers WHERE vats_login=?", (login,)).fetchone()[0]
            text = process(conn, settings, login, dept, day, redo=a.redo, summary=not a.no_summary)
            if not text:
                continue
            print("\n" + "=" * 70 + "\n" + text + "\n")
            if a.apply and settings.watchdog_bot_token and settings.watchdog_chat_id:
                send_telegram(settings.watchdog_bot_token, settings.watchdog_chat_id, text)
                sent += 1
    if a.apply:
        print(f"отправлено сообщений: {sent}")
    return 0


def default_logins(conn) -> list[str]:
    """Кого разбирать по умолчанию: все активные менеджеры прозвона и поиска из базы (отдел растёт — код менять не нужно).
    Запасной список — если таблица managers вдруг пуста."""
    rows = conn.execute("SELECT vats_login FROM managers WHERE active=1 AND is_demo=0 AND dept IN ('прозвон','поиск') ORDER BY vats_login").fetchall()
    return [r[0] for r in rows] or list(LOGINS)


def guarded() -> int:
    """Сторож: при --apply любая поломка уходит в тот же чат, иначе отчёт тихо не придёт (урок «механизм без сторожа»)."""
    try:
        return main()
    except Exception as exc:  # noqa: BLE001
        if "--apply" in sys.argv:
            s = get_settings()
            if s.watchdog_bot_token and s.watchdog_chat_id:
                send_telegram(s.watchdog_bot_token, s.watchdog_chat_id, f"Тренерский отчёт не собран: {type(exc).__name__}: {str(exc)[:300]}")
        raise


if __name__ == "__main__":
    raise SystemExit(guarded())
