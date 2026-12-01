"""Платёж из 1С без связи с компанией: контрагент берётся по ИНН из служебного поля/описания (01.12.2026, платёж CКБП-003587)."""
import sqlite3

from app import company_index as ci
from app import payments_ui as pu

DESC = "[1С:CКБП-003587] Загружено из 1С: поступление на р/с. Вид операции: Оплата покупателя. Плательщик: НАТС ООО, ИНН 7717727466. Организация: СК ТЕХНОРЕСУРС ООО."


def pay(customs=None, desc=DESC, payer=None):
    rel = {"payer": {"data": {"type": "companies", "id": "42"}}} if payer else {}
    return {"id": "93234", "attributes": {"amount": "17649210.0", "direction": "income", "status": "not_executed", "description": desc, "customs": customs or {}}, "relationships": rel}


def conn_with(*companies):
    c = sqlite3.connect(":memory:")
    ci.ensure(c)
    for cid, inn, name, created in companies:
        c.execute("INSERT INTO company_index (id, inn, kpp, name, created, archived, seen_at) VALUES (?,?,?,?,?,0,0)", (cid, inn, "", name, created))
    return c


def test_payer_found_by_inn_from_custom_field():
    row = pu._row_with_payer(conn_with(("1058446", "7717727466", 'ООО "НАТС"', "2025-01-01")), pay({"custom-30007": "7717727466.0"}), {}, {})
    assert row[16] == "1058446" and row[17] == 'ООО "НАТС"' and row[18] == "7717727466"


def test_inn_from_description_when_no_custom_field():
    row = pu._row_with_payer(conn_with(("7", "7717727466", "НАТС", "2024-05-05")), pay(), {}, {})
    assert row[16] == "7" and row[18] == "7717727466"


def test_duplicates_take_the_oldest_card():
    row = pu._row_with_payer(conn_with(("9", "7717727466", "НАТС-дубль", "2026-10-16"), ("3", "7717727466", "НАТС", "2023-01-01")), pay(), {}, {})
    assert row[16] == "3"


def test_company_missing_in_index_keeps_name_from_description():
    row = pu._row_with_payer(conn_with(), pay(), {}, {})
    assert row[16] is None and row[17] == "НАТС ООО" and row[18] == "7717727466"


def test_existing_link_and_missing_inn_are_untouched():
    inc = {("companies", "42"): {"name": "Связанная компания", "inn": "1111111111"}}
    row = pu._row_with_payer(conn_with(("1", "7717727466", "X", "2020")), pay(payer=True), inc, {})
    assert row[16] == "42" and row[17] == "Связанная компания" and row[18] == "1111111111"
    row = pu._row_with_payer(conn_with(), pay(desc="Платёж без реквизитов"), {}, {})
    assert row[16] is None and row[17] is None and row[18] is None
