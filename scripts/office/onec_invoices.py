#!/usr/bin/env python
"""Счета на оплату покупателям из бухгалтерской 1С за период — JSON в stdout (ТОЛЬКО ЧТЕНИЕ). Запускать на офисе.

    onec_invoices.py --since 2026-11-01 [--until 2026-11-30]

По каждому проведённому счёту: номер, дата, сумма, НДС, комментарий (менеджер и даты), ответственный менеджер,
наша организация, покупатель (название, ИНН, КПП), договор и строки (услуга, количество, цена, сумма, ставка НДС).
Нужен `dashboard/scripts/load_1c_invoices.py` (загрузка счетов в раздел «Счета» Synergy, к компаниям).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.expanduser("~/scan_registry"))
import onec  # noqa: E402

E = "Document_СчетНаОплатуПокупателю"
EMPTY = "00000000-0000-0000-0000-000000000000"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--until")
    a = ap.parse_args()
    od = onec.OData()
    flt = f"Date ge datetime'{a.since}T00:00:00' and DeletionMark eq false"
    if a.until:
        flt += f" and Date le datetime'{a.until}T23:59:59'"
    rows = od.get(E, {"$top": 3000, "$orderby": "Date", "$filter": flt})["value"]
    cache = {}

    def one(ent, ref):
        if not ref or ref == EMPTY:
            return {}
        if (ent, ref) not in cache:
            try:
                v = od.get(ent, {"$filter": f"Ref_Key eq guid'{ref}'", "$top": 1})["value"]
                cache[(ent, ref)] = v[0] if v else {}
            except Exception:
                cache[(ent, ref)] = {}
        return cache[(ent, ref)]

    def unit_of(nom_ref):
        """Единица измерения строки: у номенклатуры, краткое название из классификатора («рейс», «смен», «сут»…). Нет — пусто (счёт тогда не формируем)."""
        n = one("Catalog_Номенклатура", nom_ref)
        u = one("Catalog_КлассификаторЕдиницИзмерения", n.get("ЕдиницаИзмерения_Key"))
        return u.get("Description") or ""

    legal_kind = {}

    def legal_address(cp):
        """Юридический адрес контрагента из контактной информации (вид «Юридический адрес»)."""
        for row in cp.get("КонтактнаяИнформация") or []:
            if row.get("Тип") != "Адрес":
                continue
            k = row.get("Вид_Key")
            if k not in legal_kind:
                legal_kind[k] = (one("Catalog_ВидыКонтактнойИнформации", k).get("Description") or "")
            if legal_kind[k].strip().lower() == "юридический адрес" and row.get("Представление"):
                return row["Представление"]
        return ""

    out = []
    for r in rows:
        if not r.get("Posted"):
            continue
        cp = one("Catalog_Контрагенты", r.get("Контрагент_Key"))
        org = one("Catalog_Организации", r.get("Организация_Key"))
        who = one("Catalog_Пользователи", r.get("Ответственный_Key"))
        dog = one("Catalog_ДоговорыКонтрагентов", r.get("ДоговорКонтрагента_Key"))
        try:
            lines = od.get(f"{E}(guid'{r['Ref_Key']}')/Товары", {"$top": 100})["value"]
        except Exception:
            lines = []
        out.append({
            "ref": r["Ref_Key"], "number": r["Number"], "date": r["Date"], "amount": r["СуммаДокумента"], "vat_included": r.get("СуммаВключаетНДС"),
            "comment": r.get("Комментарий") or "", "manager": who.get("Description") or "", "org_inn": org.get("ИНН") or "", "org_name": org.get("Description") or "",
            "cp_name": cp.get("Description") or "", "cp_full_name": cp.get("НаименованиеПолное") or cp.get("Description") or "", "cp_address": legal_address(cp), "cp_inn": cp.get("ИНН") or "", "cp_kpp": cp.get("КПП") or "", "contract": dog.get("Description") or "",
            "lines": [{"text": l.get("Содержание") or "", "qty": l.get("Количество"), "price": l.get("Цена"), "sum": l.get("Сумма"),
                       "vat_rate": l.get("СтавкаНДС"), "vat": l.get("СуммаНДС"), "unit": unit_of(l.get("Номенклатура"))} for l in lines]})
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
