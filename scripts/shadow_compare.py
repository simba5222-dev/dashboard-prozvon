"""Сверка теневого экземпляра «финансов» на офисе с рабочим на Амстердаме (только чтение с обеих сторон).

    scripts/shadow_compare.py          — печатает результат, код выхода 1 при расхождении
Офисный экземпляр слушает 127.0.0.1:8096 на офисе; к нему ходим через ssh-туннель (ключ пользователя agent, алиас `office`)."""
import json
import subprocess
import sys
import time
import urllib.request

A, O = "http://127.0.0.1:8081", "http://127.0.0.1:18096"


def get(base, path):
    return json.load(urllib.request.urlopen(base + path, timeout=90))


def ids(d):
    return [x.get("id") for x in d.get("rows", [])]


def check():
    bad = []
    months = get(A, "/uat-test/api/ledger?month=").get("months", [])[:3]
    for m in months:
        a, o = get(A, f"/uat-test/api/ledger?month={m}"), get(O, f"/uat-test/api/ledger?month={m}")
        sig = lambda l: ([(r["id"], r["status"], r["total_zp"]) for r in l["rows"]], [(p["name"], round(p["accrued"], 2), round(p["payable"], 2)) for p in l["payroll"]])
        if sig(a) != sig(o):
            bad.append(f"УАТ-Тест {m}: ведомость или статусы сделок различаются")
    if len(get(A, "/uat-test/api/state")["cz"]) != len(get(O, "/uat-test/api/state")["cz"]):
        bad.append("УАТ-Тест: реестр ЦЗ различается")
    for tab in ("wait", "done", "all"):
        a, o = get(A, f"/payments/api/list?tab={tab}&limit=100"), get(O, f"/payments/api/list?tab={tab}&limit=100")
        if a["total"] != o["total"] or set(ids(a)) != set(ids(o)):
            bad.append(f"Платежи, вкладка {tab}: Амстердам {a['total']}, офис {o['total']}")
    a, o = get(A, "/payments/api/inv/list?tab=unpaid&limit=100"), get(O, "/payments/api/inv/list?tab=unpaid&limit=100")
    if a["total"] != o["total"]:
        bad.append(f"Счета (неоплаченные): Амстердам {a['total']}, офис {o['total']}")
    return bad


def main():
    tun = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-N", "-L", "18096:127.0.0.1:8096", "office"])
    try:
        time.sleep(3)
        bad = check()
        if bad:                       # платёж мог прийти между двумя опросами — перепроверяем через минуту
            time.sleep(60)
            bad = check()
        print("сверка:", "РАСХОЖДЕНИЙ НЕТ" if not bad else "РАСХОЖДЕНИЯ:\n  " + "\n  ".join(bad))
        sys.exit(1 if bad else 0)
    finally:
        tun.terminate()


main()
