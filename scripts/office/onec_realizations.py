#!/usr/bin/env python
"""Реализации из бухгалтерской 1С по номерам — JSON в stdout (ТОЛЬКО ЧТЕНИЕ). Запускать на офисе (~/scan_registry).

    echo '["CКБП-002687","МТР-000123"]' | onec_realizations.py

По каждому номеру: дата, сумма, проведён ли, организация, покупатель (название, ИНН), договор, комментарий, строки.
У СК первая буква номера в 1С бывает латинской C — пробуем оба написания.
"""
import json, os, sys
sys.path.insert(0, os.path.expanduser("~/scan_registry"))
import onec  # noqa: E402

ENT = "Document_РеализацияТоваровУслуг"
od = onec.OData()
orgs = {o["Ref_Key"]: o["Description"] for o in od.get("Catalog_Организации", {"$top": 100, "$select": "Ref_Key,Description"})["value"]}
cps = {}


def cp(ref):
    if ref not in cps:
        try:
            v = od.get("Catalog_Контрагенты", {"$filter": f"Ref_Key eq guid'{ref}'", "$top": 1, "$select": "Description,ИНН"})["value"]
            cps[ref] = (v[0]["Description"], v[0]["ИНН"]) if v else ("", "")
        except Exception:
            cps[ref] = ("", "")
    return cps[ref]


def variants(n):
    n = n.strip()
    out = [n, n.replace("С", "C", 1), n.replace("C", "С", 1)]   # кириллическая С / латинская C
    return list(dict.fromkeys(out))


def doc(r):
    lines = []
    for tab in ("Услуги", "Товары"):
        try:
            lines += [{"text": l.get("Содержание") or "", "qty": l.get("Количество"), "price": l.get("Цена"),
                       "sum": l.get("Сумма"), "vat": l.get("СуммаНДС")} for l in od.get(f"{ENT}(guid'{r['Ref_Key']}')/{tab}", {"$top": 100})["value"]]
        except Exception:
            pass
    name, inn = cp(r.get("Контрагент_Key"))
    return {"number": r["Number"], "date": str(r["Date"])[:10], "posted": bool(r.get("Posted")),
            "amount": r.get("СуммаДокумента"), "org": orgs.get(r.get("Организация_Key"), ""), "cp": name, "inn": inn,
            "comment": r.get("Комментарий") or "", "lines": lines}


def one(number):
    # номера в 1С повторяются по годам — отдаём ВСЕ документы с таким номером, выбор делает вызывающий (по ИНН и дате)
    found = []
    for num in variants(number):
        try:
            rows = od.get(ENT, {"$top": 20, "$orderby": "Date desc", "$filter": f"Number eq '{num}' and DeletionMark eq false"})["value"]
        except Exception:
            rows = []
        found += rows
    docs = [doc(r) for r in found]
    return {"want": number, "docs": docs}


nums = json.load(sys.stdin)
print(json.dumps([one(n) for n in nums], ensure_ascii=False))
