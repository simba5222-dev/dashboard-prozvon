#!/usr/bin/env python
"""Поток 5: просев исходящих звонков менеджеров (запускается таймером).

    ./scripts/outbound_screen.py --days 1
    ./scripts/outbound_screen.py --days 3 --limit 20

Режим — DASH_OUTBOUND_MODE: off | show (по умолчанию) | live. Работает под claude.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import outbound  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import connect, init_schema  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=1)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = Settings()
    conn = connect(settings.db_path)
    init_schema(conn)
    print(outbound.run(conn, settings, args.days, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
