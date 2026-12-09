#!/usr/bin/env python
"""Ночной пересчёт показателей менеджеров в таблицу kpi_daily (одна строка на человека и день).

    sudo -u claude .venv/bin/python scripts/kpi_rebuild.py                 последние 14 дней, все менеджеры прозвона и поиска
    sudo -u claude .venv/bin/python scripts/kpi_rebuild.py --days 2        только вчера и сегодня (после разбора в течение дня)
    sudo -u claude .venv/bin/python scripts/kpi_rebuild.py --since 2026-08-10   всё с начала звонков

Страница «Аналитика звонков» читает эти строки и открывается мгновенно при любом числе менеджеров.
Звонки и разборы только читаются; пишется одна таблица kpi_daily. Новые менеджеры подхватываются из таблицы managers.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import kpi  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import connect  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--since")
    ap.add_argument("--login", action="append")
    a = ap.parse_args()
    logging.basicConfig(level="INFO", format="%(levelname)s %(message)s")
    s = get_settings()
    conn = connect(s.db_path)
    today = date.today()
    since = a.since or str(today - timedelta(days=a.days - 1))
    logins = a.login or [r["vats_login"] for r in conn.execute(
        "select vats_login from managers where active=1 and is_demo=0 and dept in ('прозвон','поиск')")]
    n = kpi.rebuild(conn, logins, since, str(today), s.talk_threshold_sec)
    print(f"kpi_daily: пересчитано дней {n} ({len(logins)} менеджеров, с {since})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
