#!/usr/bin/env python
"""Воронка рекламных звонков: звонок -> контакт -> заявки и сделки после звонка (только чтение Synergy).

Вход: data/warehouse/ad_calls_office.json (разобранные входящие потока 1 с офиса: телефон клиента, номер, на который
позвонили (`diversion` — рекламная линия), время). Контакт ищем сначала в `numbers`, потом по CRM (`find_contact`).
Выход: data/warehouse/ad_funnel.json — по звонку: контакт, заявки и сделки этого контакта с датой создания, этапом и источником.
Кэш по контакту: повторные запуски дозапрашивают только новое.
"""
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402

SRC = ROOT / "data/warehouse/ad_calls_office.json"
OUT = ROOT / "data/warehouse/ad_funnel.json"


def p10(v):
    return re.sub(r"\D", "", v or "")[-10:]


def rel_items(q):
    inc = {(i["type"], str(i["id"])): i.get("attributes") or {} for i in q.get("included") or []}
    return inc


def main():
    s = get_settings()
    cl = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=60.0)
    db = sqlite3.connect(f"file:{ROOT / 'data/dashboard.db'}?mode=ro", uri=True, timeout=30)
    known = {r[0]: r[1] for r in db.execute("SELECT phone10, contact_id FROM numbers WHERE contact_id <> ''")}
    calls = json.loads(SRC.read_text(encoding="utf-8"))
    try:
        cache = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    contacts = cache.get("contacts", {})
    phones = sorted({p10(c["phone"]) for c in calls if p10(c["phone"])})
    print(f"звонков {len(calls)}, телефонов {len(phones)}, контактов в кэше {len(contacts)}", flush=True)
    for n, ph in enumerate(phones, 1):
        if ph in contacts and time.time() - contacts[ph].get("at", 0) < 12 * 3600:
            continue                       # свежая запись; старше 12 ч — перечитываем: этапы заявок меняются
        cid = known.get(ph) or (contacts.get(ph) or {}).get("contact_id")
        if not cid:
            c = co.find_contact(cl, ph)
            cid = str(c["id"]) if c else ""
        rec = {"contact_id": cid, "orders": [], "deals": [], "at": time.time()}
        if cid:
            for kind in ("orders",):
                try:
                    q = cl.get(f"contacts/{cid}/{kind}", per_page=50, sort="-created-at", include="stage,source,deals,company")
                except Exception as e:  # noqa: BLE001
                    rec[f"{kind}_error"] = str(e)[:80]
                    continue
                inc = rel_items(q)
                for d in q.get("data") or []:
                    a = d.get("attributes") or {}
                    rl = d.get("relationships") or {}
                    st = (rl.get("stage") or {}).get("data")
                    sr = (rl.get("source") or {}).get("data")
                    stg = inc.get(("deal-stages" if kind == "deals" else "order-stages", str(st["id"])), {}) if st else {}
                    if st and not stg:   # тип этапа у заявок называется иначе — берём любой
                        stg = next((v for (t, i), v in inc.items() if i == str(st["id"])), {})
                    dl = [str(x["id"]) for x in ((rl.get("deals") or {}).get("data") or [])]
                    cp = (rl.get("company") or {}).get("data")
                    rec[kind].append({"deal_ids": dl, "company_id": str(cp["id"]) if cp else "", "id": str(d["id"]), "number": a.get("number"), "created": str(a.get("created-at") or ""),
                                      "stage": stg.get("name"), "kind": stg.get("kind"),
                                      "source": (next((v.get("name") for (t, i), v in inc.items() if sr and i == str(sr["id"]) and "source" in t), None))})
                time.sleep(0.2)
        contacts[ph] = rec
        if n % 25 == 0:
            OUT.write_text(json.dumps({"contacts": contacts}, ensure_ascii=False), encoding="utf-8")
            print(f"  {n}/{len(phones)}", flush=True)
    OUT.write_text(json.dumps({"contacts": contacts}, ensure_ascii=False), encoding="utf-8")
    print("готово", len(contacts), "контактов найдено:", sum(1 for v in contacts.values() if v["contact_id"]), flush=True)


if __name__ == "__main__":
    main()
