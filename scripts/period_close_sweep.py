#!/usr/bin/env python
"""Сторож закрытия периода (раз в 5 минут): подбирает «Период закрыт» без вебхука. Под claude: sudo -u claude .venv/bin/python scripts/period_close_sweep.py"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import period_close  # noqa: E402
from app.collector import SynergyClient  # noqa: E402
from app.config import Settings  # noqa: E402
from app.invoice_request import connect  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = Settings()
    if not s.period_close_enabled:
        print("закрытие периода выключено (DASH_PERIOD_CLOSE_ENABLED)")
        return 0
    conn = period_close.connect_db(connect(s.db_path))
    client = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                           min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)

    def notify(text: str) -> None:
        import httpx
        from app.invoice_request import CA_BUNDLE
        if s.max_token and s.period_notify_user:
            httpx.post(f"{s.max_api.rstrip('/')}/messages", params={"user_id": s.period_notify_user}, json={"text": text},
                       headers={"Authorization": s.max_token}, timeout=20.0, verify=str(CA_BUNDLE) if CA_BUNDLE.exists() else True)
    print(period_close.sweep(conn, s, client, notify))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
