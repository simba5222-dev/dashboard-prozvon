#!/usr/bin/env python
"""Сухой прогон: что бы мы записали в CRM по разобранным звонкам менеджера. В Synergy ничего не пишет.

    sudo -u claude .venv/bin/python scripts/coach_crm.py --login ткачевин --date 2026-11-18
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import coach_crm as cc  # noqa: E402
from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.crm_write import CrmWriter  # noqa: E402
from app.db import connect  # noqa: E402

BASE_URL = "https://72-56-25-105.nip.io/dashboard"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--login", default="ткачевин")
    ap.add_argument("--date", required=True)
    a = ap.parse_args()
    logging.basicConfig(level="WARNING")
    s = get_settings()
    conn = connect(s.db_path)
    conn.execute(cc.TABLE)
    client = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token)
    writer = CrmWriter(client, apply=False)
    rows = conn.execute("""SELECT c.call_uid, c.result_json, k.client_phone, k.started_at, k.duration_sec
                           FROM coach_calls c JOIN calls k ON k.uid=c.call_uid
                           WHERE c.vats_login=? AND c.local_date=? ORDER BY k.started_at""", (a.login, a.date)).fetchall()
    n = 0
    for uid, raw, phone, started, dur in rows:
        res = json.loads(raw)
        if not res.get("relevant"):
            continue
        n += 1
        link = f"{BASE_URL}/call/{uid}"
        print("=" * 78)
        print(f"№{n} · {(datetime.fromisoformat(str(started)) + timedelta(hours=3)).strftime('%H:%M') if str(started).endswith('+00:00') else str(started)[11:16]} · {dur} с · {phone} · {link}")
        call_id = writer.find_call(uid)
        print(f"Звонок в Synergy: {call_id or 'НЕ НАЙДЕН'}")
        for f, v in cc.plan_call(res, link).items():
            print(f"  [звонок] {f}: {str(v)[:900]}")
        contact = co.find_contact(client, phone)
        if not contact:
            print("  [клиент] контакт в Synergy не найден — запись отложим")
            continue
        cid = contact["id"]
        current = (contact.get("attributes") or {}).get("customs") or {}
        mine = {r[0]: r[1] for r in conn.execute(
            "SELECT field, value FROM coach_crm_writes WHERE target='contact' AND target_id=?", (cid,))}
        plan = cc.plan_contact(res, a.date, current, mine)
        nm = " ".join(str((contact.get("attributes") or {}).get(k) or "") for k in ("last-name", "first-name")).strip()
        print(f"  клиент: {nm} (контакт {cid})")
        if not plan:
            print("  [клиент] ничего нового записать нет")
        for f, (v, why) in plan.items():
            print(f"  [клиент] {f}: {'— ' + why if v is None else str(v) + '   (' + why + ')'}")
    print(f"\nРазговоров по делу: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
