#!/usr/bin/env python
"""Сторож базы дашборда (01.12.2026): раз в 5 минут проверяет, что база не «залипла». Только чтение + мгновенная пробная блокировка.

Поводом стал сбой 01.12: журнал записи (WAL) вырос до 4,4 ГБ, а фоновые задачи шесть часов падали с «database is locked» и никто не знал.
Проверки:
  0. список платежей обновлялся не позже 30 минут назад (вчера 30.11–01.12 он стоял почти сутки, никто не заметил);
  1. размер data/dashboard.db-wal больше порога (по умолчанию 256 МБ; в норме он несколько МБ) — значит, контрольные точки не идут;
  2. не удаётся взять базу на запись за 5 секунд два раза подряд — значит, кто-то держит блокировку.
Сообщение в Telegram один раз на начало неполадки и один раз на восстановление. Лечение — по заметке feedback-sqlite-lock-and-engagement-01-12.

    .venv/bin/python scripts/db_watch.py [--dry]      # --dry: только напечатать, ничего не слать и не запоминать
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))   # скрипт запускает systemd без PYTHONPATH: без этого «No module named app»
DB = ROOT / "data" / "dashboard.db"
STATE = ROOT / "data" / "db_watch.json"
WAL_LIMIT_MB = float(os.environ.get("DBW_WAL_MB", "256"))
LOCK_FAILS_TO_ALERT = 2
SYNC_MAX_MIN = float(os.environ.get("DBW_SYNC_MIN", "30"))   # платежи из Synergy должны обновляться чаще, чем раз в 30 минут (в норме — секунды)


def probe_write(db: Path, timeout: float = 5.0) -> bool:
    """Можно ли взять базу на запись (и сразу отпустить)? Ничего не пишет."""
    c = sqlite3.connect(str(db), timeout=timeout)
    try:
        c.execute("BEGIN IMMEDIATE")
        c.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        c.close()


def sync_age_min(db: Path) -> float | None:
    """Сколько минут назад последний раз успешно обновлялся список платежей (pay_meta.synced). Нет данных — None."""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        r = c.execute("SELECT v FROM pay_meta WHERE k = 'synced'").fetchone()
        return (time.time() - float(r[0])) / 60 if r else None
    except sqlite3.Error:
        return None
    finally:
        c.close()


def evaluate(state: dict, wal_mb: float, write_ok: bool, sync_min: float | None = None) -> tuple[dict, list[str]]:
    """Чистая логика: по прошлому состоянию и свежим замерам — новое состояние и сообщения. Тестируется отдельно."""
    fails = 0 if write_ok else int(state.get("lock_fails", 0)) + 1
    problems = []
    if wal_mb > WAL_LIMIT_MB:
        problems.append(f"журнал записи вырос до {wal_mb:.0f} МБ (норма — единицы МБ, порог {WAL_LIMIT_MB:.0f})")
    if fails >= LOCK_FAILS_TO_ALERT:
        problems.append(f"базу не удаётся взять на запись уже {fails} проверки подряд (кто-то держит блокировку)")
    if sync_min is not None and sync_min > SYNC_MAX_MIN:
        problems.append(f"список платежей не обновлялся {sync_min / 60:.1f} ч (норма — секунды): помощники видят устаревшие данные")
    new = {"lock_fails": fails, "alerted": bool(problems), "wal_mb": round(wal_mb, 1), "at": int(time.time())}
    msgs = []
    if problems and not state.get("alerted"):
        msgs.append("⚠️ База дашборда: " + "; ".join(problems) + ". Что делать: остановить dashboard-engagement, перезапустить dashboard, "
                    "затем PRAGMA wal_checkpoint(TRUNCATE) под claude (заметка feedback-sqlite-lock-and-engagement-01-12).")
    if not problems and state.get("alerted"):
        msgs.append(f"✅ База дашборда в норме: журнал записи {wal_mb:.0f} МБ, запись проходит.")
    return new, msgs


def notify(text: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts" / "notify_telegram.py"), text], check=True, cwd=str(ROOT), timeout=60)


def main() -> int:
    dry = "--dry" in sys.argv
    wal = DB.with_name(DB.name + "-wal")
    wal_mb = wal.stat().st_size / 1048576 if wal.exists() else 0.0
    ok = probe_write(DB)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    from app.config import get_settings
    # после переноса финансов на офис (роль calls) платежи в этой базе не обновляются — это норма, а не поломка
    new, msgs = evaluate(state, wal_mb, ok, None if get_settings().role == "calls" else sync_age_min(DB))
    print(f"журнал записи {wal_mb:.1f} МБ, запись {'проходит' if ok else 'НЕ проходит'}, подряд неудач {new['lock_fails']}, сообщений {len(msgs)}")
    for m in msgs:
        print(m)
        if not dry:
            notify(m)
    if not dry:
        STATE.write_text(json.dumps(new))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
