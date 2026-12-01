#!/usr/bin/env python
"""Тренерские отчёты по Ткачевину и Никитину — в MAX, в группу «Личный помощник» (02.12.2026, по просьбе владельца: отчёты за 01.12 к 9:00).

    sudo -u claude .venv/bin/python scripts/coach_report_max.py --date 2026-12-01              показать, не отправлять
    sudo -u claude .venv/bin/python scripts/coach_report_max.py --date 2026-12-01 --apply      отправить в MAX
    ... --force                                                                                 отправить повторно
    ... --check                                                                                 сторож: если за дату не отправлено — сообщение в Telegram

Ежедневно (с 02.12.2026) запускается ПОСЛЕ разбора звонков: `ExecStartPost` службы `dashboard-coach-report` (таймер 08:15), поэтому отправка идёт сразу, как отчёты готовы, и никогда
не стартует параллельно с разбором. Сторож `dashboard-coach-max-check` (09:05) оповещает в Telegram, если отчёты есть, а в MAX не ушли.
Тексты берутся из таблицы `coach_reports` (их собирает coach_report.py). Кого из двоих в этот день не было на звонках (нет отчёта) — пропускается; нет ни одного (выходной) — тихо выходим.
`--generate` — если отчётов нет, сначала запустить coach_report.py за эту дату (только для ручного запуска). Длинный отчёт режется по строкам на сообщения до 3800 знаков.
Один день — одна отправка на человека (data/coach_max_sent.json). Сбой при --apply уходит в Telegram: отчёт не должен пропасть молча.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
LOGINS = ("ткачевин", "никитин")
MARK = ROOT / "data" / "coach_max_sent.json"
DB = ROOT / "data" / "dashboard.db"
MAX_LEN = 3800


def env(path: str) -> dict:
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("\"' ")
    return out


def send(text: str) -> str:
    tok = env("/home/claude/max/.env")["MAX_TOKEN"]
    chat = env("/home/claude/assistant/.env")["ASSISTANT_MAX_CHAT_ID"]
    r = httpx.post("https://platform-api2.max.ru/messages", params={"chat_id": chat}, json={"text": text}, headers={"Authorization": tok}, timeout=30,
                   verify="/etc/ssl/certs/ca-certificates.crt")           # сертификат Минцифры стоит в системном списке, у certifi его нет
    r.raise_for_status()
    return str(((r.json().get("message") or {}).get("body") or {}).get("mid"))


def chunks(text: str) -> list[str]:
    """Режем по строкам, чтобы не рвать слова и ссылки."""
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > MAX_LEN:                                         # одна сверхдлинная строка
            out.append(line[:MAX_LEN]); line = line[MAX_LEN:]
        if len(cur) + len(line) + 1 > MAX_LEN and cur:
            out.append(cur); cur = ""
        cur += ("\n" if cur else "") + line
    if cur:
        out.append(cur)
    return out


def load(day: str, generate: bool = False) -> dict[str, str]:
    def read():
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            return {r[0]: r[1] for r in conn.execute("SELECT vats_login, text FROM coach_reports WHERE local_date=?", (day,))}
        finally:
            conn.close()
    got = read()
    if generate and not all(l in got for l in LOGINS):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "coach_report.py"), "--date", day], check=True, cwd=str(ROOT), capture_output=True, timeout=3000)
        got = read()
    return {l: got[l] for l in LOGINS if l in got}


def worked(day: str) -> list[str]:
    """Кто из двоих в этот день реально говорил по телефону (разговор от 20 с): у них отчёт обязан быть. Так сторож замечает и «отчёт не собрался», а не только «не ушёл»."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute("SELECT DISTINCT vats_login FROM calls WHERE local_date=? AND duration_sec>=20", (day,)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    have = {r[0] for r in rows}
    return [l for l in LOGINS if l in have]


def notify(text: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts" / "notify_telegram.py"), text], cwd=str(ROOT), check=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=str(date.today() - timedelta(days=1)))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--generate", action="store_true", help="если отчётов нет — сначала собрать (разбор звонков)")
    a = ap.parse_args()
    sent = json.loads(MARK.read_text(encoding="utf-8")) if MARK.exists() else {}
    if a.check:
        reports = load(a.date)
        expected = [l for l in LOGINS if l in reports or l in worked(a.date)]
        if not expected:
            print("за", a.date, "звонков и отчётов нет (выходной) — проверять нечего")
            return 0
        lost = [l for l in expected if l not in reports]
        if lost:
            notify(f"Тренерский отчёт за {a.date} не собран по: {', '.join(lost)} (звонки были, отчёта в базе нет). Смотреть journalctl -u dashboard-coach-report; запустить: scripts/coach_report.py --date {a.date} --apply")
            print("НЕ собран:", lost, "— оповещение ушло в Telegram")
            return 1
        if all(l in sent.get(a.date, {}) for l in expected):
            print("за", a.date, "отправлено:", ", ".join(expected))
            return 0
        notify(f"Отчёты по менеджерам за {a.date} не ушли в MAX. Запустить вручную: scripts/coach_report_max.py --date {a.date} --apply")
        print("НЕ отправлено — оповещение ушло в Telegram")
        return 1
    try:
        reports = load(a.date, a.generate)
        if not reports:
            print(f"отчётов за {a.date} нет (выходной или звонков не было) — отправлять нечего")
            return 0
        for login, text in reports.items():
            parts = chunks(text)
            print(f"== {login}: {len(text)} знаков, сообщений {len(parts)}")
            if not a.apply:
                print(text[:1500])
                continue
            if login in sent.get(a.date, {}) and not a.force:
                print("уже отправлено")
                continue
            mids = [send(p) for p in parts]
            sent.setdefault(a.date, {})[login] = mids
            MARK.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")
            print("отправлено в MAX:", mids)
        return 0
    except Exception as exc:  # noqa: BLE001
        if a.apply:
            notify(f"Отчёты по Ткачевину и Никитину за {a.date} в MAX не отправились: {type(exc).__name__}: {str(exc)[:200]}")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
