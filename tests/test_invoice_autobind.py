"""Автопривязка счёта к сделке по запросу: ИНН, сумма, адрес, дата работ (09.12.2026). Строки взяты из настоящих счетов."""
import json
import sqlite3
from datetime import date, datetime

import pytest

from app import invoice_autobind as ab

import itertools
_n = itertools.count()
NOW = datetime(2026, 12, 9, 18, 0)


@pytest.mark.parametrize("req,inv,ok", [
    ("192148, г Санкт-Петербург, ул Автогенная, д 6", "Услуги автокрана, ул. Автогенная д 6, 09.12.2026", True),
    ("197198, г Санкт-Петербург, ул Рентгена, д 5А", "Услуги автовышки, ул Рентгена, д 5, 12.12.2026.", True),
    ("197760, г Санкт-Петербург, г Кронштадт", "Услуги экскаватора-погрузчика, Кронштадт, 07.12.2026.", True),
    ("Шоссе Революции 84, л.Ж", "Услуги манипулятора 7т стрела, Шоссе Революции 84, л.Ж, 08.12.2026.", True),
    ("191036, г Санкт-Петербург, Прудковский пер, д 1/8 литера А", "Услуги фронтального погрузчика 2м3, Прудковский пер. 1/8 литер А, 09.12.2026", True),
    ("192148, г Санкт-Петербург, ул Автогенная, д 6", "Услуги автокрана, ул. Рентгена д 6, 09.12.2026", False),       # другая улица
    ("192148, г Санкт-Петербург, ул Автогенная, д 6", "Услуги автокрана, ул. Автогенная д 9, 09.12.2026", False),    # другой дом
    ("ул Автогенная, д 6", "Услуги автокрана, 09.12.2026", False),                                                    # в счёте нет адреса
    ("", "Услуги, ул Автогенная 6, 09.12.2026", False),                                                               # в запросе нет адреса
])
def test_address(req, inv, ok):
    assert (ab.check_address(req, inv) is None) is ok


def test_dates():
    assert ab.check_dates(date(2026, 12, 7), "Услуги, Кронштадт, 07.12.2026.") is None
    assert "дата работ" in ab.check_dates(date(2026, 12, 7), "Услуги, Кронштадт, 09.12.2026")
    assert ab.check_dates(date(2026, 12, 8), "Услуги, Кронштадт, 07.12.2026 - 09.12.2026") is None       # период накрывает начало
    assert "период" in ab.check_dates(date(2026, 12, 12), "Услуги, 07.12.2026 - 09.12.2026")
    assert "нет даты работ" in ab.check_dates(date(2026, 12, 7), "Услуги, Кронштадт")
    assert "нет даты начала" in ab.check_dates(None, "Услуги, 07.12.2026")


def test_parse_request():
    t = ("🧾 Запрос счёта по сделке №66997\nКлиент: ИП Демченко ИНН : 290219349564\nНачало работ: 07.12.2026\n"
         "Адрес объекта: 197760, г Санкт-Петербург, г Кронштадт\nСумма за услугу: 48 000 ₽")
    r = ab.parse_request(t)
    assert r == {"inn": "290219349564", "address": "197760, г Санкт-Петербург, г Кронштадт", "start": date(2026, 12, 7), "deal_number": "66997"}


def make(tmp_path, *, inv_amount=48000.0, inv_text="Услуги экскаватора-погрузчика, Кронштадт, 07.12.2026.", inv_inn="290219349564", extra_req=False):
    c = sqlite3.connect(tmp_path / f"a{next(_n)}.db")
    c.executescript("""
      CREATE TABLE invoice_requests (id INTEGER PRIMARY KEY, deal_id TEXT, created_at TEXT, status TEXT, kind TEXT, text TEXT, total TEXT);
      CREATE TABLE inv_cache (id TEXT PRIMARY KEY, number TEXT, issued TEXT, amount REAL, status TEXT, payer_inn TEXT, payer_name TEXT, deal_id TEXT);
      CREATE TABLE onec_invoice_json (number TEXT PRIMARY KEY, data TEXT);""")
    req = ("🧾 Запрос счёта по сделке №66997\nКлиент: ИП Демченко ИНН : 290219349564\nНачало работ: 07.12.2026\n"
           "Адрес объекта: 197760, г Санкт-Петербург, г Кронштадт\nСумма за услугу: 48 000 ₽")
    c.execute("INSERT INTO invoice_requests VALUES (47, '3644309', '2026-12-09T09:37:02', 'sent', 'invoice', ?, '48000.0')", (req,))
    if extra_req:
        c.execute("INSERT INTO invoice_requests VALUES (48, '3644500', '2026-12-09T10:00:00', 'sent', 'invoice', ?, '48000.0')", (req.replace("66997", "67000"),))
    c.execute("INSERT INTO inv_cache VALUES ('68677', 'БСБП-000423', '2026-12-09', ?, 'not_paid', ?, 'ИП Демченко', NULL)", (inv_amount, inv_inn))
    c.execute("INSERT INTO onec_invoice_json VALUES ('БСБП-000423', ?)", (json.dumps({"lines": [{"text": inv_text}]}),))
    c.commit()
    return c


def test_all_match_binds(tmp_path):
    r = ab.plan(make(tmp_path), NOW)
    assert len(r) == 1 and r[0]["kind"] == "bind" and r[0]["deal_id"] == "3644309" and r[0]["request_id"] == 47


def test_other_amount_or_inn_is_ignored(tmp_path):
    assert ab.plan(make(tmp_path, inv_amount=52000.0), NOW) == []
    assert ab.plan(make(tmp_path, inv_inn="7800000000"), NOW) == []


def test_wrong_address_or_date_goes_to_people(tmp_path):
    r = ab.plan(make(tmp_path, inv_text="Услуги экскаватора, ул Рентгена д 5, 07.12.2026"), NOW)
    assert r[0]["kind"] == "review" and "адрес" in r[0]["why"][0]
    r = ab.plan(make(tmp_path, inv_text="Услуги экскаватора, Кронштадт, 10.12.2026"), NOW)
    assert r[0]["kind"] == "review" and "дата" in r[0]["why"][0]


def test_two_requests_for_one_invoice_goes_to_people(tmp_path):
    r = ab.plan(make(tmp_path, extra_req=True), NOW)
    assert len(r) == 1 and r[0]["kind"] == "review" and "несколько запросов" in r[0]["why"][0]


def test_deal_with_bound_invoice_of_same_amount_is_skipped(tmp_path):
    c = make(tmp_path)
    c.execute("INSERT INTO inv_cache VALUES ('1', 'X-1', '2026-12-08', 48000, 'not_paid', '290219349564', 'a', '3644309')")
    c.commit()
    assert ab.plan(c, NOW) == []


def test_old_request_and_invoice_before_request_are_ignored(tmp_path):
    c = make(tmp_path)
    c.execute("UPDATE invoice_requests SET created_at='2026-11-01T10:00:00'"); c.commit()
    assert ab.plan(c, NOW) == []


def test_invoice_issued_before_request_binds_if_everything_matches(tmp_path):
    c = make(tmp_path)
    c.execute("UPDATE inv_cache SET issued='2026-12-07'"); c.commit()       # счёт выставлен до запроса: адрес и дата работ всё равно сошлись
    assert ab.plan(c, NOW)[0]["kind"] == "bind"


def test_empty_address_line_does_not_swallow_next_line():
    t = "🧾 Запрос\nКлиент: АО ИНН : 7729702280\nАдрес объекта:\nЦ наша: 3250.0\nМенеджер(ы): Иван"
    assert ab.parse_request(t)["address"] == ""
