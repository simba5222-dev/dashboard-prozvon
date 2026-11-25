#!/usr/bin/env python
"""Выгрузить историю звонков ВАТС за последние дни в файл (под agent: ходит на офисный сервер по ssh).

    .venv/bin/python scripts/vats_history_fetch.py --days 2 --out data/vats_recent.json

Нужна, потому что звонки, которые мы получаем через Synergy, теряют длительность, ссылку на запись и номер
нашей линии; `vats_repair_calls.py` (под claude) исправляет их по этому файлу.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402

REMOTE = r'''
import datetime, json, httpx
from dotenv import dotenv_values
env = dotenv_values("/home/user/asr-webhook/.env")
base = env["ASR_MEGAFON_VATS_URL"].rstrip("/"); key = env["ASR_MEGAFON_API_TOKEN"]
rows = []
d = datetime.date.today() - datetime.timedelta(days=DAYS)
end = datetime.date.today() + datetime.timedelta(days=1)
while d < end:
    k = min(d + datetime.timedelta(days=2), end)
    r = httpx.get(base + "/history/json", params={"start": d.strftime("%Y-%m-%dT00:00:00"), "end": k.strftime("%Y-%m-%dT00:00:00")},
                  headers={"X-API-KEY": key}, timeout=300)
    r.raise_for_status(); rows.extend(r.json()); d = k
print(json.dumps(rows, ensure_ascii=False))
'''


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    s = Settings(_env_file=None)
    done = subprocess.run(["ssh", "-i", s.record_ssh_key, "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", s.record_ssh_host,
                           "cd /home/user/asr-webhook && .venv/bin/python -"],
                          input=REMOTE.replace("DAYS", str(args.days)), capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        print("история ВАТС не получена:", done.stderr[:300])
        return 1
    rows = json.loads(done.stdout)
    tmp = Path(args.out + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o664)
    tmp.replace(args.out)
    print(f"звонков в истории: {len(rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
