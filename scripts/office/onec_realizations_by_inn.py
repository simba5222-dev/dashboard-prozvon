#!/usr/bin/env python
"""Реализации из бухгалтерской 1С по ИНН покупателя за период — JSON в stdout (ТОЛЬКО ЧТЕНИЕ). Запускать на офисе (~/scan_registry).

    echo '[{"inn":"7813639420","since":"2026-11-01"}]' | onec_realizations_by_inn.py

Нужен, когда в сделке CRM не указан номер реализации: дашборд сам подбирает документ по ИНН, сумме и датам.
По каждому ИНН отдаёт все неудалённые реализации с `since` (у одного ИНН в 1С может быть несколько контрагентов-двойников — берём всех).
Строк документа (услуги/товары) не запрашиваем: для подбора они не нужны, а запрос на каждый документ тяжёлый.
"""
import json, os, sys
sys.path.insert(0, os.path.expanduser("~/scan_registry"))
import onec  # noqa: E402

ENT = "Document_РеализацияТоваровУслуг"
od = onec.OData()
orgs = {o["Ref_Key"]: o["Description"] for o in od.get("Catalog_Организации", {"$top": 100, "$select": "Ref_Key,Description"})["value"]}


def one(req):
    inn, since = str(req["inn"]).strip(), str(req.get("since") or "2026-01-01")[:10]
    refs = {}
    try:
        for c in od.get("Catalog_Контрагенты", {"$filter": f"ИНН eq '{inn}'", "$top": 10, "$select": "Ref_Key,Description,ИНН"})["value"]:
            refs[c["Ref_Key"]] = c["Description"]
    except Exception:
        pass
    docs = []
    for ref, name in refs.items():
        try:
            rows = od.get(ENT, {"$top": 200, "$orderby": "Date desc",
                                "$filter": f"Контрагент_Key eq guid'{ref}' and Date ge datetime'{since}T00:00:00' and DeletionMark eq false"})["value"]
        except Exception:
            rows = []
        for r in rows:
            docs.append({"number": r["Number"], "date": str(r["Date"])[:10], "posted": bool(r.get("Posted")), "amount": r.get("СуммаДокумента"),
                         "org": orgs.get(r.get("Организация_Key"), ""), "cp": name, "inn": inn, "comment": r.get("Комментарий") or "", "lines": []})
    return {"inn": inn, "since": since, "docs": docs}


print(json.dumps([one(r) for r in json.load(sys.stdin)], ensure_ascii=False))
