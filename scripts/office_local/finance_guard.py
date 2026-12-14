#!/usr/bin/env python3
"""Сторож финансов на офисе (09.12.2026).

  finance_guard.py backup   ночная копия finance.db (sqlite backup API), хранить 14 дней
  finance_guard.py check    проверка: упавшие службы finance-*, давно не работавшие таймеры, свежесть копии, место на диске;
                            о проблеме пишет владельцу в личку MAX (раз в сутки по каждой), о выздоровлении — один раз.
Только чтение рабочей базы и systemctl; в CRM и 1С не пишет."""
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
import ssl
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path.home()
DB = HOME / "finance/data/finance.db"
BK = HOME / "backups/finance"
STATE = HOME / "finance/data/guard_state.json"
CONF = HOME / "finance/secrets.conf"
OWNER = "15348652"
CA = "/home/claude/max/app/certs/russian_trusted.pem"
# служба -> через сколько секунд тишины бить тревогу (интервал таймера x3, недельная — 8 суток)
SERVICES = {"payments": 3600, "invoices": 1800, "deal-payments": 3600, "period-close": 1800,
            "payment-auto": 1800, "invoice-autobind": 3600, "uat-autoload": 7200, "balances": 8 * 86400}


def conf(key):
    for line in CONF.read_text().splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def backup():
    BK.mkdir(parents=True, exist_ok=True)
    out = BK / f"finance-{datetime.now():%Y%m%d}.db"
    tmp = out.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(tmp)
    src.backup(dst)
    ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    dst.close()
    src.close()
    if ok != "ok":
        tmp.unlink()
        sys.exit(f"копия не прошла проверку целостности: {ok}")
    os.replace(tmp, out)
    for f in BK.glob("finance-*.db"):
        if time.time() - f.stat().st_mtime > 14 * 86400:
            f.unlink()
    print("копия:", out, out.stat().st_size)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True).stdout.strip()


def problems():
    out = {}
    for name, limit in SERVICES.items():
        unit = f"finance-{name}.service"
        # падение: строка «Failed with result» в журнале за окно службы; одна тревога на одно падение
        log = sh("journalctl", "-u", unit, "--since", f"-{limit} seconds", "-g", "Failed with result",
                 "--no-pager", "-o", "short-iso").splitlines()
        log = [l for l in log if "Failed with result" in l]
        # после падения служба успешно отработала (строка «Finished» позже) — тревогу не повторяем (14.12.2026: недельная
        # служба балансов поправлена 11.12, а сторож напоминал о падении 07.12 каждые сутки до конца окна в 8 суток)
        if log:
            ok_log = [l for l in sh("journalctl", "-u", unit, "--since", f"-{limit} seconds", "-g", "Finished finance",
                                    "--no-pager", "-o", "short-iso").splitlines() if "Finished" in l]
            if ok_log and ok_log[-1].split()[0] > log[-1].split()[0]:
                log = []
        if log:
            out[f"fail:{name}:{log[-1].split()[0]}"] = f"{unit} упала ({log[-1].split()[0][:16].replace('T', ' ')}), смотрите journalctl -u {unit}"
        # тишина: таймер давно не запускал службу
        ts = sh("systemctl", "show", f"finance-{name}.timer", "-p", "LastTriggerUSec", "--value")
        try:
            t = datetime.strptime(ts.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S").timestamp()
            if time.time() - t > limit:
                out[f"stale:{name}"] = f"{unit} не запускалась {int((time.time() - t) / 3600)} ч"
        except ValueError:
            out[f"stale:{name}"] = f"таймер {name} ни разу не срабатывал"
    if sh("systemctl", "is-active", "finance-web.service") != "active":
        out["web"] = "finance-web не работает"
    copies = sorted(BK.glob("finance-*.db"))
    if not copies or time.time() - copies[-1].stat().st_mtime > 26 * 3600:
        out["backup"] = "копия базы финансов старше 26 часов"
    st = os.statvfs("/")
    if st.f_bavail * st.f_frsize < 20 * 2**30:
        out["disk"] = "на диске меньше 20 ГБ"
    return out


def send(text):
    ca = conf("DASH_MAX_CA") or CA
    ctx = ssl.create_default_context(cafile=ca) if os.path.exists(ca) else None
    req = urllib.request.Request("https://platform-api2.max.ru/messages?user_id=" + OWNER,
                                 data=json.dumps({"text": text}).encode(), method="POST",
                                 headers={"Authorization": conf("DASH_MAX_TOKEN"), "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20, context=ctx).read()


def check():
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = time.time()
    cur = problems()
    new = {k: t for k, t in cur.items() if now - state.get(k, 0) > 86400}
    if new:
        send("⚠️ Финансы (офис):\n" + "\n".join("• " + t for t in new.values()))   # сбой отправки — состояние не сохраняется, повтор через 15 мин
        for k in new:
            state[k] = now
    state = {k: v for k, v in state.items() if k in cur}
    STATE.write_text(json.dumps(state))
    print("проблем:", len(cur), "новых:", len(new))
    for t in cur.values():
        print(" -", t)


if __name__ == "__main__":
    {"backup": backup, "check": check}[sys.argv[1]]()
