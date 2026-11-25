#!/usr/bin/env python
"""Фоновый загрузчик записей по запросу страницы обучения (служба под agent: ходит на офис по ssh).

Страница, открыв звонок без записи, кладёт файл data/fetch_queue/<uid>.req (телефон клиента и время заявки).
Здесь он подхватывается за пару секунд: находим звонок в истории ВАТС, скачиваем запись в data/records/<ВАТС-uid>.mp3
и пишем <uid>.done с результатом: ok / no_record (клиент не дозвонился: записи не существует) / no_call.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.vats_match import match_call  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QUEUE = ROOT / "data" / "fetch_queue"
RECORDS = ROOT / "data" / "records"
HIST = ROOT / "data" / "vats_recent.json"
REMOTE = ("cd /home/user/asr-webhook && set -a && . ./.env && set +a && "
          'curl -sS --fail --max-time 120 -u "$ASR_MEGAFON_RECORD_LOGIN:$ASR_MEGAFON_RECORD_PASSWORD" {url}')
S = Settings(_env_file=None)


def history(max_age: float = 20.0) -> list[dict]:
    """История ВАТС за 2 дня; не старше max_age секунд (иначе перечитываем с офиса)."""
    if not HIST.exists() or time.time() - HIST.stat().st_mtime > max_age:
        subprocess.run([sys.executable, str(ROOT / "scripts" / "vats_history_fetch.py"), "--days", "1", "--out", str(HIST)],
                       capture_output=True, timeout=300)
    try:
        return json.loads(HIST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def download(url: str, dest: Path) -> bool:
    cmd = ["ssh", "-i", S.record_ssh_key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", S.record_ssh_host,
           REMOTE.format(url=shlex.quote(url))]
    done = subprocess.run(cmd, capture_output=True, timeout=180)
    if done.returncode != 0 or len(done.stdout) < 1024:
        return False
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(done.stdout)
    os.chmod(tmp, 0o664)
    tmp.replace(dest)
    return True


def process(req: Path) -> None:
    data = json.loads(req.read_text(encoding="utf-8"))
    uid = data["uid"]
    result = {"state": "no_call", "uid": uid}
    call = match_call(history(), data.get("phone10", ""), data["created"], int(data.get("window") or 600), data.get("line10", ""))
    if call is None and time.time() - HIST.stat().st_mtime > 1:   # звонок мог закончиться только что
        call = match_call(history(max_age=0), data.get("phone10", ""), data["created"], int(data.get("window") or 600), data.get("line10", ""))
    if call is not None:
        if not call.get("record") or int(call.get("duration") or 0) <= 0:
            result = {"state": "no_record", "uid": uid, "status": call.get("status", "")}
        else:
            dest = RECORDS / f"{call['uid']}.mp3"
            ok = dest.exists() or download(call["record"], dest)
            result = ({"state": "ok", "uid": uid, "audio_uid": call["uid"], "duration": int(call.get("duration") or 0)}
                      if ok else {"state": "no_call", "uid": uid, "error": "запись не скачалась"})
    out = QUEUE / f"{uid}.done"
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.chmod(out, 0o664)
    req.unlink(missing_ok=True)
    print(time.strftime("%H:%M:%S"), uid, result["state"], flush=True)


def main() -> int:
    QUEUE.mkdir(parents=True, exist_ok=True)
    while True:
        for req in sorted(QUEUE.glob("*.req")):
            try:
                process(req)
            except Exception as exc:  # noqa: BLE001 - один плохой запрос не должен остановить службу
                print("ошибка запроса", req.name, exc, flush=True)
                req.unlink(missing_ok=True)
        time.sleep(2)


if __name__ == "__main__":
    raise SystemExit(main())
