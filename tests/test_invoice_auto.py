"""Автосчёт, режим показа: PDF по данным 1С уходит только владельцу; проверки ИНН/суммы/MAX видны; повторная привязка не дублирует."""
import sqlite3

import pytest

from app import invoice_auto as ia
from app import invoice_pdf as ip

pytestmark = pytest.mark.skipif("7814715762" not in ip.orgs(), reason="нет образцов счетов (data/invoice_assets)")

INV = {"ref": "r1", "number": "АВБП-000416", "date": "2026-11-12T00:00:00", "amount": 150000, "vat_included": True, "org_inn": "7814715762", "org_name": "АВТОЛАЙН ООО",
       "cp_name": "СМУ-75 ООО", "cp_full_name": 'ООО "СМУ-75"', "cp_inn": "2320223546", "cp_kpp": "231701001", "cp_address": "354340, г Сочи", "contract": "Договор 1",
       "lines": [{"text": "Услуги трала", "qty": 1, "unit": "рейс", "price": 150000, "sum": 150000, "vat_rate": "НДС22", "vat": 27049.18}]}


class Client:
    def __init__(self, inn="2320223546", with_manager=True, no_main_company=False, field_inn=None):
        self.inn, self.with_manager, self.no_main_company, self.field_inn = inn, with_manager, no_main_company, field_inn

    def get(self, path, **kw):
        assert path.startswith("deals/")
        rel = {"company": {"data": None if self.no_main_company else {"type": "companies", "id": "5"}}}
        inc = [{"type": "companies", "id": "5", "attributes": {"inn": self.inn}}]
        cust = {"custom-16356": self.field_inn} if self.field_inn else {}
        if self.with_manager:
            rel["responsible"] = {"data": {"type": "users", "id": "9"}}
            inc.append({"type": "users", "id": "9", "attributes": {"last-name": "Иванов", "first-name": "Иван"}})
        return {"data": {"id": "77", "attributes": {"number": 70123, "name": "Сделка", "customs": cust}, "relationships": rel}, "included": inc}


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(ia, "OUT_DIR", tmp_path / "out")
    c = sqlite3.connect(tmp_path / "t.db")
    c.execute("CREATE TABLE inv_cache (id TEXT PRIMARY KEY, number TEXT, issued TEXT, amount REAL, payer_inn TEXT, payer_name TEXT)")
    c.execute("INSERT INTO inv_cache VALUES ('1', 'АВБП-000416', '2026-11-12', 150000, '2320223546', 'СМУ-75')")
    ia.store(c, [INV])
    return c


def run(conn, client=None, has_max=True, iid="1", mode="show"):
    sent = []
    r = ia.process(conn, client or Client(), lambda owner, pdf, text: sent.append((owner, pdf, text)), iid, "77", "Помощник", mode, "15348652",
                   lambda uid, fio: 111 if has_max else None)
    return r, sent


def test_ok_goes_to_owner_only(conn):
    r, sent = run(conn)
    assert r["status"] == "shown" and len(sent) == 1
    owner, pdf, text = sent[0]
    assert owner == "15348652" and pdf.exists() and pdf.stat().st_size > 5000
    assert "НЕ отправлено" in text and "ушёл бы менеджеру" in text and "Иванов Иван" in text and "ИНН плательщика = ИНН клиента сделки" in text


def test_second_binding_does_not_duplicate(conn):
    run(conn)
    r, sent = run(conn)
    assert r["status"] == "dup" and sent == []


def test_inn_mismatch_is_flagged(conn):
    r, sent = run(conn, Client(inn="7700000000"))
    assert r["status"] == "problem" and "ИНН плательщика в 1С" in r["note"] and "не ушёл бы" in sent[0][2]


def test_inn_taken_from_deal_field_when_main_company_empty(conn):
    # сделка №66868 (14.12.2026): связь «company» пуста, компания в списке компаний и «ИНН З» заполнены — это не расхождение
    r, sent = run(conn, Client(inn="", no_main_company=True, field_inn="2320223546"))
    assert r["status"] != "problem", r["note"]


def test_manager_without_max_is_flagged(conn):
    r, sent = run(conn, has_max=False)
    assert r["status"] == "problem" and "не подключён MAX" in r["note"]


def test_amount_mismatch_is_flagged(conn):
    conn.execute("UPDATE inv_cache SET amount = 100000"); conn.commit()
    r, sent = run(conn)
    assert r["status"] == "problem" and "сумма в 1С" in r["note"]


def test_unknown_org_not_built(conn):
    ia.store(conn, [{**INV, "org_inn": "2901228614", "org_name": "МСК ТЕХНОРЕСУРС ООО"}])
    r, sent = run(conn)
    assert r["status"] == "skipped" and "нет образца" in r["note"] and sent == []


def test_no_1c_data_and_missing_unit(conn):
    conn.execute("INSERT INTO inv_cache VALUES ('2', 'АВБП-009999', '2026-11-12', 1, '2320223546', 'x')"); conn.commit()
    r, sent = run(conn, iid="2")
    assert r["status"] == "no_data" and sent == []
    ia.store(conn, [{**INV, "lines": [{**INV["lines"][0], "unit": ""}]}])
    r, sent = run(conn)
    assert r["status"] == "skipped" and "единицы" in r["note"] and sent == []


def test_live_sends_to_manager_and_copy_to_owner(conn):
    r, sent = run(conn, mode="live")
    assert r["status"] == "sent" and [s[0] for s in sent] == ["111", "15348652"]
    assert "Счёт по вашей сделке" in sent[0][2] and "отправлен менеджеру" in sent[1][2]
    r2, sent2 = run(conn, mode="live")
    assert r2["status"] == "dup" and sent2 == []


def test_force_resends_corrected_invoice_after_1c_edit(conn):
    run(conn, mode="live")
    sent = []
    r = ia.process(conn, Client(), lambda owner, pdf, text: sent.append((owner, text)), "1", "77", "Помощник", "live", "15348652", lambda uid, fio: 111, force=True)
    assert r["status"] == "sent" and sent[0][0] == "111" and "ИСПРАВЛЕННЫЙ" in sent[0][1] and "Исправленный автосчёт отправлен" in sent[1][1]


def test_live_problem_goes_only_to_owner(conn):
    r, sent = run(conn, Client(inn="7700000000"), mode="live")
    assert r["status"] == "problem" and [s[0] for s in sent] == ["15348652"] and "НЕ отправлен" in sent[0][2]
    r, sent = run(conn, has_max=False, iid="1", mode="live")   # повтор того же счёта не шлём
    assert r["status"] == "dup"


def test_unsent_notice_tells_helpers_when_manager_did_not_get_invoice(conn):
    conn.execute("CREATE TABLE invoice_requests (id INTEGER PRIMARY KEY, deal_id TEXT, created_at TEXT, status TEXT, kind TEXT)")
    conn.execute("INSERT INTO invoice_requests VALUES (47, '77', '2026-12-09T09:37:02', 'sent', 'invoice')")
    r, _ = run(conn)                                    # режим показа: менеджеру не уходит
    txt = ia.unsent_notice(conn, "1", "77", "Александр", r)
    assert "НЕ отправлен" in txt and "запроса №47" in txt and "АВБП-000416" in txt


def test_unsent_notice_without_request_says_send_manually(conn):
    conn.execute("CREATE TABLE invoice_requests (id INTEGER PRIMARY KEY, deal_id TEXT, created_at TEXT, status TEXT, kind TEXT)")
    txt = ia.unsent_notice(conn, "1", "77", "Александр", {"status": "skipped", "note": "PDF не собран: нет адреса покупателя"})
    assert "нет адреса покупателя" in txt and "вручную" in txt


def test_no_notice_when_sent_or_repeat(conn):
    assert ia.unsent_notice(conn, "1", "77", "А", {"status": "sent"}) is None
    assert ia.unsent_notice(conn, "1", "77", "А", {"status": "dup"}) is None
