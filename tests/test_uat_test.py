"""УАТ-Тест: расчёт ЗП по ТЗ. Эталон — строки из Excel «ЗП Ткачевин 10.2026» (лист 10.2026)."""
import sqlite3

import pytest

from app import uat_test as u


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(u.SCHEMA)
    c.execute("INSERT INTO uat_tax (org, rate, start) VALUES ('СК Техноресурс', 20, '2026-01-01')")
    c.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('1','М-СПБ',30,'2026-01-01')")
    c.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('2','М-СПБ',25,'2026-01-01')")
    return c


def deal(**kw):
    d = dict(sum_z=40000.0, form_z="БН", org_z="СК Техноресурс", sum_i=25000.0, form_i="БН", org_i="СК Техноресурс",
             start="2026-10-07", end="2026-10-07", inn_z="7802455157")
    d.update(kw)
    return d


def test_excel_golden_lider_servis(conn):
    r = u.calc_deal(conn, deal(), [{"manager_id": "1", "name": "А", "share": 1.0}])
    assert not r["errors"]
    assert r["delta"] == 9836.07            # Excel AC3
    assert r["participants"][0]["zp"] == 2950.82   # Excel AE3 при 30%


def test_cash_has_no_taxes(conn):
    r = u.calc_deal(conn, deal(sum_z=59500.0, form_z="Нал", sum_i=59500.0, form_i="БН"), [{"manager_id": "1", "name": "А", "share": 1.0}])
    assert r["income"]["vat"] == 0 and r["income"]["np"] == 0
    assert r["delta"] == 20483.61           # Excel AC2


def test_shares_must_sum_to_one(conn):
    r = u.calc_deal(conn, deal(), [{"manager_id": "1", "name": "А", "share": 0.5}, {"manager_id": "2", "name": "Б", "share": 0.4}])
    assert any("1,00" in e for e in r["errors"])


def test_negative_share_with_tech_user(conn):
    conn.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('9','М-СПБ',0,'2026-01-01')")
    r = u.calc_deal(conn, deal(sum_z=10000.0, form_z="Нал", sum_i=110000.0, form_i="Нал"),
                    [{"manager_id": "1", "name": "А", "share": -0.4}, {"manager_id": "9", "name": "ТП", "share": 1.4}])
    assert not r["errors"] and r["delta"] == -100000.0
    assert r["participants"][0]["delta"] == 40000.0 and r["participants"][0]["zp"] == 12000.0
    assert r["participants"][1]["zp"] == 0.0


def test_no_rate_blocks_not_guesses(conn):
    r = u.calc_deal(conn, deal(), [{"manager_id": "77", "name": "Новый", "share": 1.0}])
    assert r["errors"] and r["participants"][0]["zp"] is None


def test_missing_org_tax_blocks(conn):
    r = u.calc_deal(conn, deal(org_i="Левое ЮЛ"), [{"manager_id": "1", "name": "А", "share": 1.0}])
    assert r["delta"] is None and "Левое ЮЛ" in r["errors"][0]


def test_cz_personal_beats_group_and_group_needed(conn):
    conn.execute("INSERT INTO uat_cz (inn, name, subj_type, subject, rate, start) VALUES ('555','ЦЗ','group','М-СПБ',10,'2026-01-01')")
    conn.execute("INSERT INTO uat_cz (inn, name, subj_type, subject, rate, start) VALUES ('555','ЦЗ','user','2',20,'2026-01-01')")
    assert u.pick_rate(conn, "1", "А", "555", "2026-10-07") == (10.0, "ЦЗ: группа М-СПБ")
    assert u.pick_rate(conn, "2", "Б", "555", "2026-10-07") == (20.0, "ЦЗ: персональная")
    assert u.pick_rate(conn, "1", "А", "999", "2026-10-07")[0] == 30.0     # не ЦЗ — индивидуальная


def test_rate_valid_from_date(conn):
    conn.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('1','М-СПБ',35,'2026-11-01')")
    assert u.pick_rate(conn, "1", "А", "", "2026-10-31")[0] == 30.0
    assert u.pick_rate(conn, "1", "А", "", "2026-11-05")[0] == 35.0


def test_start_must_be_first_of_month():
    assert u._check_start("2026-11-01") is None
    assert u._check_start("2026-11-15")


def test_import_excel_row_matches_excel(conn):
    row = {"A": "2026-10-14", "B": "2026-10-14", "E": "ПЕТРОСТАЛЬ", "F": "7805059786", "I": "СК", "J": "БН", "L": 48000, "U": "СК", "V": "БН",
           "X": 33000, "AC": 9836.07, "AD": 0.3, "AE": 2950.82, "D": "автовышка", "AI": "Оплачено"}
    assert u.import_excel_report(conn, "t", "xl-1", "Тест", [row], {}) == 1
    deal = __import__("json").loads(conn.execute("SELECT data FROM uat_deals").fetchone()[0])
    res = u.calc_deal(conn, deal, u._shares(conn, deal["id"]))
    assert res["participants"][0]["zp"] == 2950.82 and not res["errors"]


def test_onec_realization_matching_by_customer_and_year():
    """Номер реализации в 1С повторяется по годам: берём документ с тем же заказчиком и близкой датой."""
    import sqlite3, json
    from app import uat_test as u
    conn = sqlite3.connect(":memory:"); conn.row_factory = sqlite3.Row; conn.executescript(u.SCHEMA)
    docs = [{"number": "СКБП-1", "date": "2023-08-31", "amount": 100.0, "posted": True, "org": "СК", "cp": "ИВАННИКОВ", "inn": "1", "lines": []},
            {"number": "СКБП-1", "date": "2026-10-06", "amount": 54750.0, "posted": True, "org": "СК", "cp": "МИДАС ООО", "inn": "7800000001", "lines": []}]
    rc = {"kind": "ОплатаПокупателя", "ref": "r1", "number": "5", "date": "2026-10-20T00:00:00", "amount": 60000.0, "counterparty": "МИДАС ООО", "inn": "7800000001",
          "org": "СК", "pp_number": "77", "lines": [{"sum": 54750.0, "rel": "CКБП-1", "rel_date": "2026-10-06", "inv": "9"}]}
    u.store_1c(conn, [{"want": "СКБП-1", "docs": docs}], [rc])
    deal = {"realiz_no": "СКБП-1", "customer": "МИДАС ООО", "inn_z": "7800000001", "start": "2026-10-02"}
    o = u.onec_for_deal(conn, deal)
    assert o["found"] and o["date"] == "2026-10-06" and o["paid"] == 54750.0 and o["matched_by"] == "ИНН"
    assert u.onec_for_deal(conn, {**deal, "customer": "ДРУГОЙ", "inn_z": "999"})["found"] is False
    assert u._onec_flags(o, 54750.0, "none")[0]["level"] == "info"
    assert u._onec_flags(o, 54750.0, "paid") == []


def test_auto_link_executor_docs_one_to_one_and_twin():
    import sqlite3, json
    from app import uat_test as u
    conn = sqlite3.connect(":memory:"); conn.row_factory = sqlite3.Row; conn.executescript(u.SCHEMA)
    posts = [{"number": "СКБП-1", "date": "2026-10-02", "posted": True, "amount": 29000.0, "org": "СК ТЕХНОРЕСУРС ООО"},
             {"number": "СКБП-2", "date": "2026-10-20", "posted": True, "amount": 33000.0, "org": "СК ТЕХНОРЕСУРС ООО"}]
    u.store_executors(conn, [{"inn": "7816707630", "cp": ["КАРГО ЛОГИСТИК ООО"], "docs": {}, "payments": [], "postings": posts}])
    mk = lambda i, s, st: {"id": i, "exec_inn": "7816707630", "exec_name": "КАРГО ЛОГИСТИК ООО", "sum_i": s, "start": st, "org_i": "СК Техноресурс", "inn_z": "1"}
    a, b, c, d = mk("a", 28999.98, "2026-10-02"), mk("b", 28999.98, "2026-10-02"), mk("c", 39375.0, "2026-10-19"), mk("d", 18000.0, "2026-10-03")
    d["exec_name"] = "Жарченко Антон ИП"
    res = u.auto_link_executor_docs(conn, [a, b, c, d])
    assert a["exec_auto"]["status"] == "linked" and a["exec_auto"]["doc"]["number"] == "СКБП-1" and a["exec_auto"]["confidence"] == "high"
    assert b["exec_auto"]["status"] == "twin"                       # одна и та же сделка из файла второго менеджера
    assert c["exec_auto"]["status"] == "amount_mismatch" and c["exec_auto"]["doc"]["number"] == "СКБП-2"
    assert {e["type"] for e in res["exceptions"]} >= {"amount_mismatch", "name_inn_mismatch"}
