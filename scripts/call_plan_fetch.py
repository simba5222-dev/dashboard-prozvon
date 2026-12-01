#!/usr/bin/env python
"""Шаг 1 плана звонков: выгрузить из Synergy все сделки с компаниями, контактами и стадией. Только чтение.

    sudo -u claude .venv/bin/python scripts/call_plan_fetch.py            продолжает с места остановки
Пишет в data/call_plan/: deals.jsonl (по строке на сделку), companies.json, contacts.json, progress.json.
"""
from __future__ import annotations

import json
import time

import httpx
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "data" / "call_plan"


def main() -> int:
    logging.basicConfig(level="WARNING")
    s = get_settings()
    cl = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token)
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=0, help="первая страница (по умолчанию — продолжить основной файл)")
    ap.add_argument("--end", type=int, default=10**9, help="последняя страница")
    ap.add_argument("--tag", default="", help="суффикс файлов для параллельного потока")
    args = ap.parse_args()
    sfx = f"_{args.tag}" if args.tag else ""
    prog_f, deals_f = OUT / f"progress{sfx}.json", OUT / f"deals{sfx}.jsonl"
    comp_f, cont_f = OUT / f"companies{sfx}.json", OUT / f"contacts{sfx}.json"
    page = args.start or (json.loads(prog_f.read_text())["next_page"] if prog_f.exists() else 1)
    if args.start and prog_f.exists():
        page = max(page, json.loads(prog_f.read_text())["next_page"])
    companies = json.loads(comp_f.read_text()) if comp_f.exists() else {}
    contacts = json.loads(cont_f.read_text()) if cont_f.exists() else {}
    total = None
    with deals_f.open("a", encoding="utf-8") as out:
        while True:
            for _try in range(40):   # лимит Synergy общий: ждём и повторяем, не теряя сделанное
                try:
                    p = cl.get("deals", include="stage,company,contact,transport-type", **{"page[number]": page})
                    break
                except httpx.HTTPError:
                    time.sleep(15)
            else:
                raise RuntimeError(f"страница {page} не отдалась")
            rows = p.get("data") or []
            total = (p.get("meta") or {}).get("page-count", total)
            if not rows or page > args.end:
                break
            inc = {(i["type"], i["id"]): i for i in p.get("included", [])}

            def ref(d, rel):
                r = (d["relationships"].get(rel) or {}).get("data")
                return (r["type"], r["id"]) if r else None

            for i in p.get("included", []):
                a = i["attributes"]
                if i["type"] == "companies":
                    companies[i["id"]] = {k: a.get(k) for k in ("name", "full-name", "inn", "general-phone", "work-phone", "other-phone")}
                elif i["type"] == "contacts":
                    contacts[i["id"]] = {k: a.get(k) for k in ("first-name", "last-name", "position", "general-phone", "mobile-phone", "work-phone", "other-phone")}
            for d in rows:
                a, cu = d["attributes"], d["attributes"].get("customs") or {}
                st, co_, ct, tt = (ref(d, k) for k in ("stage", "company", "contact", "transport-type"))
                out.write(json.dumps({
                    "id": d["id"], "created": a.get("created-at"), "amount": a.get("amount"),
                    "stage": inc[st]["attributes"].get("name") if st else None,
                    "company_id": co_[1] if co_ else None, "contact_id": ct[1] if ct else None,
                    "equipment": inc[tt]["attributes"].get("name") if tt else None,
                    "start": cu.get("custom-11912"), "end": cu.get("custom-11913"),
                    "address": cu.get("custom-77"), "client_name": cu.get("custom-28642"),
                    "inn": cu.get("custom-16356"), "responsible": (d["relationships"].get("responsible") or {}).get("data", {}) and (d["relationships"]["responsible"]["data"] or {}).get("id"),
                }, ensure_ascii=False) + "\n")
            out.flush()
            page += 1
            prog_f.write_text(json.dumps({"next_page": page, "page_count": total}))
            comp_f.write_text(json.dumps(companies, ensure_ascii=False))
            cont_f.write_text(json.dumps(contacts, ensure_ascii=False))
            if page % 50 == 0:
                print(f"страница {page} из {total}", flush=True)
    print("ГОТОВО", page - 1, "страниц")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
