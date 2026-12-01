#!/usr/bin/env python
"""Документы исполнителей из бухгалтерской 1С — JSON в stdout (ТОЛЬКО ЧТЕНИЕ). Запускать на офисе (~/scan_registry).

stdin: [{"inn": "7816707630", "numbers": ["CКБП-005719"], "since": "2026-09-01"}, ...]
По каждому исполнителю: контрагент 1С (название, ИНН), «Поступление товаров и услуг» по номерам (все документы с таким номером,
номера повторяются по годам) и банковские списания ему с даты since (сумма, назначение, платёжка, наша организация)."""
import json, os, sys
sys.path.insert(0, os.path.expanduser("~/scan_registry"))
import onec  # noqa: E402

od = onec.OData()
orgs = {o["Ref_Key"]: o["Description"] for o in od.get("Catalog_Организации", {"$top": 100, "$select": "Ref_Key,Description"})["value"]}
cps = {}


def cp_by_inn(inn):
    if inn not in cps:
        rows = od.get("Catalog_Контрагенты", {"$top": 20, "$select": "Ref_Key,Description,ИНН", "$filter": "substringof('%s',ИНН)" % inn})["value"]
        cps[inn] = [r for r in rows if "".join(ch for ch in (r.get("ИНН") or "") if ch.isdigit()) == inn]
    return cps[inn]


def cp_name(ref):
    try:
        v = od.get("Catalog_Контрагенты", {"$filter": f"Ref_Key eq guid'{ref}'", "$top": 1, "$select": "Description,ИНН"})["value"]
        return (v[0]["Description"], v[0]["ИНН"]) if v else ("", "")
    except Exception:
        return ("", "")


def variants(n):
    n = n.strip()
    return list(dict.fromkeys([n, n.replace("С", "C", 1), n.replace("C", "С", 1)]))


def postings(number):
    ENT = "Document_ПоступлениеТоваровУслуг"
    out = []
    for num in variants(number):
        try:
            rows = od.get(ENT, {"$top": 20, "$orderby": "Date desc", "$filter": f"Number eq '{num}' and DeletionMark eq false"})["value"]
        except Exception:
            rows = []
        for r in rows:
            name, inn = cp_name(r.get("Контрагент_Key"))
            lines = []
            for tab in ("Услуги", "Товары"):
                try:
                    lines += [{"text": l.get("Содержание") or "", "qty": l.get("Количество"), "price": l.get("Цена"), "sum": l.get("Сумма"), "vat": l.get("СуммаНДС")}
                              for l in od.get(f"{ENT}(guid'{r['Ref_Key']}')/{tab}", {"$top": 50})["value"]]
                except Exception:
                    pass
            out.append({"number": r["Number"], "date": str(r["Date"])[:10], "posted": bool(r.get("Posted")), "amount": r.get("СуммаДокумента"),
                        "org": orgs.get(r.get("Организация_Key"), ""), "cp": name, "inn": inn, "in_no": r.get("НомерВходящегоДокумента") or "",
                        "in_date": str(r.get("ДатаВходящегоДокумента") or "")[:10], "comment": r.get("Комментарий") or "", "lines": lines})
    return out


def all_postings(ref, since):
    """Все проведённые и непроведённые «Поступления» исполнителя с даты since — для автоматической привязки без номера."""
    ENT = "Document_ПоступлениеТоваровУслуг"
    flt = "Контрагент_Key eq guid'%s' and Date ge datetime'%sT00:00:00' and DeletionMark eq false" % (ref, since)
    try:
        rows = od.get(ENT, {"$top": 300, "$orderby": "Date", "$filter": flt})["value"]
    except Exception:
        rows = []
    return [{"number": r["Number"], "date": str(r["Date"])[:10], "posted": bool(r.get("Posted")), "amount": r.get("СуммаДокумента"),
             "org": orgs.get(r.get("Организация_Key"), ""), "in_no": r.get("НомерВходящегоДокумента") or "",
             "in_date": str(r.get("ДатаВходящегоДокумента") or "")[:10], "comment": r.get("Комментарий") or ""} for r in rows]


def payments(ref, since):
    flt = "Контрагент eq cast(guid'%s', 'Catalog_Контрагенты') and Date ge datetime'%sT00:00:00' and DeletionMark eq false" % (ref, since)
    try:
        rows = od.get("Document_СписаниеСРасчетногоСчета", {"$top": 200, "$orderby": "Date", "$filter": flt,
                      "$select": "Number,Date,Posted,СуммаДокумента,НазначениеПлатежа,Организация_Key,НомерВходящегоДокумента,ВидОперации"})["value"]
    except Exception:
        rows = []
    return [{"number": x["Number"], "date": str(x["Date"])[:10], "posted": bool(x.get("Posted")), "amount": x["СуммаДокумента"], "purpose": x.get("НазначениеПлатежа") or "",
             "org": orgs.get(x.get("Организация_Key"), ""), "kind": x.get("ВидОперации")} for x in rows]


res = []
for it in json.load(sys.stdin):
    inn = "".join(ch for ch in (it.get("inn") or "") if ch.isdigit())
    refs = cp_by_inn(inn) if len(inn) in (10, 12) else []
    item = {"inn": inn, "cp": [r["Description"] for r in refs], "docs": {}, "payments": [], "postings": []}
    for n in it.get("numbers") or []:
        item["docs"][n] = postings(n)
    for r in refs[:3]:
        item["payments"] += payments(r["Ref_Key"], it.get("since") or "2026-09-01")
        item["postings"] += all_postings(r["Ref_Key"], it.get("since") or "2026-09-01")
    res.append(item)
print(json.dumps(res, ensure_ascii=False))
