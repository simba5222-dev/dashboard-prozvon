#!/usr/bin/env python
"""Шаг 1б плана звонков: все компании Synergy с их контактами (тип, телефоны, наши поля). Только чтение."""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import collector as co  # noqa: E402
from app.config import get_settings  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "data" / "call_plan" / "company_contacts.json"


def main() -> int:
    logging.basicConfig(level="WARNING")
    s = get_settings()
    cl = co.SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token)
    import time
    import httpx
    types = {t["id"]: t["attributes"].get("name") for t in cl.get("contact-types").get("data", [])}
    prev = json.loads(OUT.read_text()) if OUT.exists() else {}
    data: dict[str, dict] = prev.get("companies", {})
    page = prev.get("next_page", 1)
    while True:
        for attempt in range(30):   # лимит Synergy общий: ждём и повторяем, не теряя сделанное
            try:
                p = cl.get("companies", include="contacts", **{"page[number]": page})
                break
            except httpx.HTTPError:
                time.sleep(20)
        else:
            raise RuntimeError(f"страница {page} не отдалась за 30 попыток")
        rows = p.get("data") or []
        if not rows:
            break
        inc = {i["id"]: i for i in p.get("included", []) if i["type"] == "contacts"}
        for c in rows:
            a = c["attributes"]
            ids = [x["id"] for x in (c["relationships"].get("contacts", {}).get("data") or [])]
            cts = []
            for i in ids:
                k = inc.get(i)
                if not k:
                    continue
                ka, cu = k["attributes"], k["attributes"].get("customs") or {}
                tr = (k["relationships"].get("contact-type", {}).get("data") or {}).get("id")
                cts.append({"id": i, "first": ka.get("first-name"), "last": ka.get("last-name"), "position": ka.get("position"),
                            "phones": [ka.get(f) for f in ("general-phone", "mobile-phone", "work-phone", "other-phone") if ka.get(f)],
                            "type": types.get(tr), "freq": cu.get("custom-30781"), "next": cu.get("custom-30779"),
                            "created": ka.get("created-at"),
                            "emails": [ka.get(f) for f in ("email", "other-email") if ka.get(f)]})
            data[c["id"]] = {"name": a.get("name"), "full": a.get("full-name"), "inn": a.get("inn"),
                             "phones": [a.get(f) for f in ("general-phone", "work-phone", "other-phone") if a.get(f)], "contacts": cts}
        page += 1
        OUT.write_text(json.dumps({"types": types, "companies": data, "next_page": page}, ensure_ascii=False))
        if page % 20 == 0:
            print("страница", page, flush=True)
    OUT.write_text(json.dumps({"types": types, "companies": data, "next_page": page, "done": True}, ensure_ascii=False))
    print("ГОТОВО компаний", len(data), "с контактами", sum(1 for v in data.values() if v["contacts"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
