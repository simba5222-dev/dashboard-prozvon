"""Выгрузка заявок и сделок CRM за последние 5 лет для анализа «снег» (ТОЛЬКО ЧТЕНИЕ, в CRM ничего не пишется).

    sudo -u claude .venv/bin/python scripts/snow_fetch.py orders [--pages N]
    sudo -u claude .venv/bin/python scripts/snow_fetch.py deals

Каждая страница списка (50 записей) запрашивается вместе со связями (тип техники, компания, контакт, ответственный, этап, статус) и
дописывается в data/snow/<вид>.jsonl; номера готовых страниц лежат в data/snow/<вид>.pages — повторный запуск продолжает с места остановки.
Заявки сортируются по дате создания (новые первыми) и читаются, пока не дойдём до границы 5 лет. У сделок дата создания — это загрузка истории
16.10.2026, поэтому читаем все сделки, а границу по реальной дате работ (custom-11912/11913) применяет анализ.
"""
import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import uat_test as u  # noqa: E402
from app.config import get_settings  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "data" / "snow"
CUT = (datetime.now(timezone.utc) - timedelta(days=5 * 365 + 2)).strftime("%Y-%m-%d")
INCLUDE = {"orders": "transport-type,contact,company,responsible,stage,status", "deals": "transport-type,contact,company,responsible,stage,status"}
KEEP_ATTR = ("name", "description", "note", "comment", "comments", "loss-comment", "amount", "cost", "profit", "number", "archived-at", "discarded-at",
             "created-at", "updated-at", "tags", "adv-source", "contact-phone", "contact-first-name", "contact-last-name", "city", "region")
lock = threading.Lock()
stop = threading.Event()


def person(a: dict) -> str:
    return " ".join(x for x in (a.get("last-name"), a.get("first-name"), a.get("middle-name")) if x).strip()


def short(v):
    if isinstance(v, str):
        return v[:1500]
    if isinstance(v, list):
        return [short(x) for x in v][:20]
    return v


def row(kind: str, x: dict, inc: dict) -> dict:
    a = x.get("attributes") or {}
    rel = x.get("relationships") or {}

    def one(name):
        d = (rel.get(name) or {}).get("data")
        return inc.get((d["type"], d["id"])) if d else None
    r = {"kind": kind, "id": x["id"], **{k: short(a.get(k)) for k in KEEP_ATTR if a.get(k) not in (None, "", [])}}
    r["customs"] = {k: short(v) for k, v in (a.get("customs") or {}).items() if v not in (None, "", [], "[]")}
    tt, st, sg, rs = one("transport-type"), one("status"), one("stage"), one("responsible")
    r["transport"] = (tt or {}).get("attributes", {}).get("name")
    r["status"] = (st or {}).get("attributes", {}).get("name")
    r["stage"] = (sg or {}).get("attributes", {}).get("name")
    r["responsible"] = person((rs or {}).get("attributes", {})) if rs else None
    c = one("company")
    if c:
        ca = c["attributes"]
        r["company"] = {"id": c["id"], "name": ca.get("name"), "inn": ca.get("inn"), "phones": [ca.get(k) for k in ("general-phone", "work-phone", "other-phone") if ca.get(k)], "email": ca.get("email")}
    ct = one("contact")
    if ct:
        ka = ct["attributes"]
        r["contact"] = {"id": ct["id"], "name": person(ka), "position": ka.get("position"), "archived": ka.get("archived-at"),
                        "phones": [ka.get(k) for k in ("mobile-phone", "general-phone", "work-phone", "other-phone") if ka.get(k)],
                        "emails": [ka.get(k) for k in ("email", "other-email") if ka.get(k)], "type": (ka.get("customs") or {}).get("custom-30616")}
    return r


def page_job(kind: str, cl, n: int, f, done: set):
    if stop.is_set() or n in done:
        return
    for attempt in range(6):
        try:
            r = cl.get(kind, **{"page[number]": n, "include": INCLUDE[kind], "sort": "-created-at"})
            break
        except Exception as e:  # noqa: BLE001
            time.sleep(3 * (attempt + 1))
            if attempt == 5:
                print(f"стр. {n}: ошибка {str(e)[:80]}", flush=True)
                return
    data = r.get("data") or []
    inc = {(i["type"], i["id"]): i for i in r.get("included") or []}
    rows = [row(kind, x, inc) for x in data]
    with lock:
        for x in rows:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
        f.flush()
        done.add(n)
        Path(OUT / f"{kind}.pages").write_text("\n".join(map(str, sorted(done))))
    if not data or (kind == "orders" and data and min(x.get("created-at", "9") for x in rows) < CUT):
        stop.set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["orders", "deals"])
    ap.add_argument("--pages", type=int, default=0, help="только первые N страниц (проба)")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    s = get_settings()
    clients = [u._client(s) for _ in range(4)]
    total = clients[0].get(a.kind, per_page=1).get("meta", {}).get("record-count") or 0
    pages = (total + 49) // 50 + 2
    if a.pages:
        pages = min(pages, a.pages)
    pf = OUT / f"{a.kind}.pages"
    done = {int(x) for x in pf.read_text().split()} if pf.exists() else set()
    print(f"{a.kind}: записей {total}, страниц {pages}, уже готово {len(done)}, граница {CUT}", flush=True)
    t0 = time.time()
    with open(OUT / f"{a.kind}.jsonl", "a", encoding="utf-8") as f, ThreadPoolExecutor(4) as ex:
        futs = [ex.submit(page_job, a.kind, clients[(n - 1) % 4], n, f, done) for n in range(1, pages + 1)]
        for i, fu in enumerate(futs):
            fu.result()
            if i % 100 == 0:
                print(f"  стр. {i}/{pages}, {int(time.time() - t0)} с", flush=True)
    print(f"готово {a.kind}: страниц {len(done)}, {int(time.time() - t0)} с", flush=True)


main()
