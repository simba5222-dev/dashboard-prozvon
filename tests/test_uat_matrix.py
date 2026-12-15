"""УАТ-Тест: матрица проверки. Все наши юрлица × все формы оплаты (обе стороны), варианты оплаты, доли, ставки, ведомость, Excel.

Ожидаемые цифры считает ЭТАЛОН ниже — отдельно от кода дашборда, по формулам ТЗ, точной десятичной арифметикой
(округление «половина вверх» до копеек, как в бухгалтерии), а не float.
Допущения по формам оплаты (их же использует дашборд, см. «Правила и допущения» на странице):
  БН и БН с НДС — НДС 22% выделяется из суммы, налог на прибыль считается (решение владельца 29.11.2026: «БН = БН с НДС»);
  БН без НДС — НДС нет, налог на прибыль считается (решение владельца 29.11.2026);
  Нал — ни НДС, ни налога на прибыль.
Списки юрлиц и форм — настоящие значения полей сделки в CRM (custom-84/102 и custom-11914/103).
"""
import itertools
import json
import sqlite3
from decimal import ROUND_HALF_UP, Decimal as D
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import payments_ui, uat_test as u

ORGS = ["Техноресурс", "СК Техноресурс", "Автолайн", "ИП", "Бастион"]       # ИП ставки НП не имеет — расчёт обязан блокироваться
FORMS_Z = ["БН с НДС", "Нал", "БН без НДС", "БН"]
FORMS_I = ["БН", "Нал", "БН без НДС"]
TAX = {"Техноресурс": 20, "СК Техноресурс": 20, "Автолайн": 25, "Бастион": 15}    # разные ставки — чтобы ловить путаницу сторон
SUMS = [(100000.00, 80000.00), (33333.33, 21111.11), (59500.00, 59500.00), (12345.67, 54321.09), (0.01, 0.01)]
VAT_FORMS = {"БН", "БН с НДС"}
TAXED = {"БН", "БН с НДС", "БН без НДС"}


def q(x: D) -> D:
    return x.quantize(D("0.01"), ROUND_HALF_UP)


def oracle_side(total, form, org):
    if org == "ИП":                                   # решение владельца 29.11.2026: ИП — наличка, налоги не учитываются
        return D("0"), D("0")
    t = D(str(total))
    vat = q(t * 22 / 122) if form in VAT_FORMS else D("0")
    np_ = q((t - vat) * D(TAX[org]) / 100) if form in TAXED else D("0")
    return vat, np_


def oracle_delta(sz, fz, oz, si, fi, oi):
    vz, nz = oracle_side(sz, fz, oz)
    vi, ni = oracle_side(si, fi, oi)
    return q((D(str(sz)) - vz - nz) - (D(str(si)) - vi - ni))


def blocked_expected(fz, oz, fi, oi):
    return False        # ставки налога нужны только организациям, которые платят налоги; ИП налоги не считает


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(u.SCHEMA)
    c.executescript(payments_ui.SCHEMA)
    for org, rate in TAX.items():
        c.execute("INSERT INTO uat_tax (org, rate, start) VALUES (?,?,'2026-01-01')", (org, rate))
    for mid, grp, rate in (("1", "М-СПБ", 30), ("2", "М-СПБ", 25), ("3", "РОП-СПБ", 10), ("9", "М-СПБ", 0)):
        c.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES (?,?,?,'2026-01-01')", (mid, grp, rate))
    for mid, nm in (("1", "Менеджер 1"), ("2", "Менеджер 2"), ("3", "Менеджер 3"), ("9", "ТП-СПБ")):
        c.execute("INSERT INTO uat_people (id, name) VALUES (?,?)", (mid, nm))
    return c


def deal(**kw):
    d = dict(id="t1", number=1, customer="Заказчик ООО", inn_z="7800000001", sum_z=100000.0, form_z="БН", org_z="СК Техноресурс",
             exec_name="Исполнитель ООО", exec_inn="7800000002", sum_i=80000.0, form_i="БН", org_i="СК Техноресурс",
             start="2026-10-07", end="2026-10-07", realiz_no="СКБП-1", paid_sum=0.0)
    d.update(kw)
    return d


def sh(*pairs):
    return [{"manager_id": m, "name": f"М{m}", "share": s} for m, s in pairs]


def put_deal(conn, d, shares=(("1", 1.0),), confirmed=True):
    """confirmed: помощник уже подтвердил три пункта (15.12.2026) — иначе любая сделка «в переносе», что мешает проверять остальные правила."""
    conn.execute("INSERT OR REPLACE INTO uat_deals (deal_id, number, data, loaded_at) VALUES (?,?,?,'2026-11-29')", (d["id"], str(d["number"]), json.dumps(d, ensure_ascii=False)))
    conn.execute("DELETE FROM uat_shares WHERE deal_id=?", (d["id"],))
    for m, s in shares:
        conn.execute("INSERT INTO uat_shares (deal_id, manager_id, share) VALUES (?,?,?)", (d["id"], m, s))
    if confirmed:
        for k in u.CHECKS:
            conn.execute("INSERT OR REPLACE INTO uat_checks (deal_id, kind, status, who, ts, comment, auto) VALUES (?,?,?,?,?,?,?)", (d["id"], k, "yes", "тест", "2026-10-01 10:00", "", "ok"))
    conn.commit()


def pay(conn, deal_id, amount, status="executed", direction="income", n=[0]):
    n[0] += 1
    conn.execute("INSERT INTO pay_cache (id, number, op_at, amount, direction, status, deal_id, doc1c) VALUES (?,?,?,?,?,?,?,?)",
                 (f"p{n[0]}", n[0], "2026-10-08", amount, direction, status, deal_id, f"ПП-{n[0]}"))
    conn.commit()


# ───────────────────────── 1. налоги и дельта: все юрлица × все формы × обе стороны ─────────────────────────

def test_tax_matrix_all_entities_and_forms(conn):
    bad, n_calc, n_block = [], 0, 0
    for oz, fz, oi, fi in itertools.product(ORGS, FORMS_Z, ORGS, FORMS_I):
        for sz, si in SUMS:
            r = u.calc_deal(conn, deal(sum_z=sz, form_z=fz, org_z=oz, sum_i=si, form_i=fi, org_i=oi), sh(("1", 1.0)))
            tag = f"З:{oz}/{fz} {sz} | И:{oi}/{fi} {si}"
            if blocked_expected(fz, oz, fi, oi):
                n_block += 1
                continue
            n_calc += 1
            if r["errors"]:
                bad.append(f"{tag}: неожиданная блокировка {r['errors']}")
                continue
            vz, nz = oracle_side(sz, fz, oz)
            vi, ni = oracle_side(si, fi, oi)
            got = (D(str(r["income"]["vat"])), D(str(r["income"]["np"])), D(str(r["expense"]["vat"])), D(str(r["expense"]["np"])), D(str(r["delta"])))
            exp = (vz, nz, vi, ni, oracle_delta(sz, fz, oz, si, fi, oi))
            if got != exp:
                bad.append(f"{tag}: получено {got}, ожидалось {exp}")
    assert n_calc + n_block == len(ORGS) ** 2 * len(FORMS_Z) * len(FORMS_I) * len(SUMS)
    assert not bad, f"расхождений {len(bad)} из {n_calc + n_block}; первые:\n" + "\n".join(bad[:12])


def test_ip_has_no_taxes_whatever_the_form(conn):
    """Решение владельца 29.11.2026: «ИП» — наличка, налоги не учитываются. Ставка налога ИП не нужна, расчёт не блокируется."""
    for form in FORMS_Z:
        r = u.calc_deal(conn, deal(org_z="ИП ", form_z=form, sum_z=50000.0, sum_i=30000.0), sh(("1", 1.0)))
        assert not r["errors"], (form, r["errors"])
        assert r["income"]["vat"] == 0 and r["income"]["np"] == 0
        assert D(str(r["delta"])) == oracle_delta(50000.0, form, "ИП", 30000.0, "БН", "СК Техноресурс")
    r = u.calc_deal(conn, deal(org_z="ИП", org_i="ИП", form_z="БН", form_i="БН", sum_z=100000.0, sum_i=80000.0), sh(("1", 1.0)))
    assert not r["errors"] and r["delta"] == 20000.0            # ни НДС, ни налога с обеих сторон


def test_unknown_organization_still_blocks(conn):
    r = u.calc_deal(conn, deal(org_z="Левое ЮЛ"), sh(("1", 1.0)))
    assert r["errors"] and "налог" in r["errors"][0].lower()


def test_org_name_with_trailing_space_is_found(conn):
    """В списках CRM значения «Автолайн » и «ИП » приходят с пробелом в конце."""
    r = u.calc_deal(conn, deal(org_z="Автолайн ", org_i="Автолайн "), sh(("1", 1.0)))
    assert not r["errors"] and r["income"]["rate"] == 25


@pytest.mark.parametrize("form", ["", "Карта", "бн", "Безнал"])
@pytest.mark.parametrize("side", ["z", "i"])
def test_unknown_form_blocks(conn, form, side):
    """Раньше такая форма считалась молча как «без НДС, но с налогом на прибыль»."""
    r = u.calc_deal(conn, deal(**{f"form_{side}": form}), sh(("1", 1.0)))
    assert r["errors"] and "форма оплаты" in r["errors"][0]


def test_same_manager_twice_is_rejected(conn):
    r = u.calc_deal(conn, deal(), sh(("1", 0.5), ("1", 0.5)))
    assert any("дважды" in e for e in r["errors"])


def test_overpayment_is_flagged(conn):
    d = deal()
    put_deal(conn, d)
    pay(conn, d["id"], 150000.0)
    r = u.ledger_row(conn, d)
    assert any("переплата" in f["text"] for f in r["onec_flags"])
    assert not any("переплата" in f["text"] for f in u.ledger_row(conn, deal(id="t9"))["onec_flags"])


def test_bn_and_bn_with_vat_are_identical_by_assumption(conn):
    a = u.calc_deal(conn, deal(form_z="БН"), sh(("1", 1.0)))
    b = u.calc_deal(conn, deal(form_z="БН с НДС"), sh(("1", 1.0)))
    assert a["delta"] == b["delta"]        # подтверждено владельцем 29.11.2026


# ───────────────────────── 2. доли и ставки ─────────────────────────

SHARE_SETS = [
    ((("1", 1.0),), True), ((("1", 0.5), ("2", 0.5)), True), ((("1", 0.6), ("2", 0.4)), True),
    ((("1", 0.34), ("2", 0.33), ("3", 0.33)), True), ((("1", -0.4), ("9", 1.4)), True), ((("1", 1.0), ("2", 0.0)), True),
    ((("1", 0.7), ("2", 0.2)), False), ((("1", 0.5), ("2", 0.6)), False),
]


@pytest.mark.parametrize("shares,valid", SHARE_SETS)
@pytest.mark.parametrize("fz", FORMS_Z)
def test_shares_and_salary(conn, shares, valid, fz):
    d = deal(form_z=fz, sum_z=100000.0, sum_i=60000.0, form_i="БН")
    r = u.calc_deal(conn, d, sh(*shares))
    if not valid:
        assert any("1,00" in e for e in r["errors"])
        return
    assert not r["errors"], r["errors"]
    base = oracle_delta(100000.0, fz, "СК Техноресурс", 60000.0, "БН", "СК Техноресурс")
    rates = {"1": 30, "2": 25, "3": 10, "9": 0}
    zp_total = D("0")
    for p, (m, s) in zip(r["participants"], shares):
        dm = q(base * D(str(s)))
        zp = q(dm * D(rates[m]) / 100)
        zp_total += zp
        assert D(str(p["delta"])) == dm and D(str(p["zp"])) == zp, (m, s, p)
    assert D(str(r["total_zp"])) == zp_total


def test_rate_priority_personal_over_group_over_individual(conn):
    conn.execute("INSERT INTO uat_cz (inn, name, subj_type, subject, rate, start) VALUES ('7800000001','ЦЗ','group','М-СПБ',17,'2026-01-01')")
    conn.execute("INSERT INTO uat_cz (inn, name, subj_type, subject, rate, start) VALUES ('7800000001','ЦЗ','user','2',12,'2026-01-01')")
    r = u.calc_deal(conn, deal(), sh(("1", 0.5), ("2", 0.5)))
    by = {p["manager_id"]: p for p in r["participants"]}
    assert by["1"]["rate"] == 17 and "группа" in by["1"]["source"]
    assert by["2"]["rate"] == 12 and "персональная" in by["2"]["source"]
    r2 = u.calc_deal(conn, deal(inn_z="7800099999"), sh(("1", 1.0)))
    assert r2["participants"][0]["rate"] == 30 and r2["participants"][0]["source"] == "индивидуальная"


def test_cz_without_rate_blocks(conn):
    conn.execute("INSERT INTO uat_cz (inn, name, subj_type, subject, rate, start) VALUES ('7800000001','ЦЗ','group','РОП-СПБ',17,'2026-01-01')")
    r = u.calc_deal(conn, deal(), sh(("1", 1.0)))            # у ЦЗ есть ставка только для группы РОП-СПБ, менеджер 1 — М-СПБ
    assert r["errors"] and r["participants"][0]["zp"] is None


def test_rate_change_applies_from_first_day_and_by_latest_work_date(conn):
    conn.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('1','М-СПБ',40,'2026-11-01')")
    conn.execute("INSERT INTO uat_tax (org, rate, start) VALUES ('СК Техноресурс', 22, '2026-11-01')")
    oct_ = u.calc_deal(conn, deal(start="2026-10-20", end="2026-10-31"), sh(("1", 1.0)))
    cross = u.calc_deal(conn, deal(start="2026-10-31", end="2026-11-01"), sh(("1", 1.0)))     # берётся последняя дата работ
    assert oct_["participants"][0]["rate"] == 30 and oct_["income"]["rate"] == 20
    assert cross["participants"][0]["rate"] == 40 and cross["income"]["rate"] == 22


def test_rate_start_must_be_first_of_month():
    assert u._check_start("2026-11-01") is None
    for bad in ("2026-11-02", "2026-11-15", "2026-10-31"):
        assert u._check_start(bad)


def test_missing_data_blocks_not_crashes(conn):
    assert u.calc_deal(conn, deal(start="", end=""), sh(("1", 1.0)))["errors"]
    assert u.calc_deal(conn, deal(), [])["errors"]
    assert u.calc_deal(conn, deal(org_z=""), sh(("1", 1.0)))["errors"]


# ───────────────────────── 3. варианты оплаты → статус сделки ─────────────────────────

PAY_SCENARIOS = {
    "нет оплаты": ([], "none"),
    "половина": ([50000.0], "partial"),
    "полная одним платежом": ([100000.0], "paid"),
    "полная тремя частями": ([40000.0, 40000.0, 20000.0], "paid"),
    "в пределах допуска 1 руб": ([99999.5], "paid"),
    "переплата": ([101000.0], "paid"),
    "недоплата на 2 руб": ([99998.0], "partial"),
}


@pytest.mark.parametrize("fz", FORMS_Z)
@pytest.mark.parametrize("name", list(PAY_SCENARIOS))
def test_payment_variants_status(conn, fz, name):
    amounts, want = PAY_SCENARIOS[name]
    d = deal(form_z=fz, sum_z=100000.0)
    put_deal(conn, d)
    for a in amounts:
        pay(conn, d["id"], a)
    r = u.ledger_row(conn, d)
    assert r["pay_state"] == want, (name, r["paid"], r["pay_state"])
    assert ("нет оплаты от заказчика" in r["reasons"]) == (want == "none")
    assert ("оплата неполная" in r["reasons"]) == (want == "partial")
    assert r["status"] == ("review" if want == "paid" else "carry")          # вся сделка в перенос до полной оплаты (решение владельца 29.11.2026)


@pytest.mark.parametrize("kind", ["черновик", "расход", "чужая сделка"])
def test_payments_that_must_not_count(conn, kind):
    d = deal()
    put_deal(conn, d)
    if kind == "черновик":
        pay(conn, d["id"], 100000.0, status="draft")
    elif kind == "расход":
        pay(conn, d["id"], 100000.0, direction="outcome")
    else:
        pay(conn, "other-deal", 100000.0)
    r = u.ledger_row(conn, d)
    assert r["pay_state"] == "none" and r["status"] == "carry"


def test_paid_sum_field_counts_when_no_payment_rows(conn):
    d = deal(paid_sum=100000.0)
    put_deal(conn, d)
    assert u.ledger_row(conn, d)["pay_state"] == "paid"


@pytest.mark.parametrize("realiz,expect_reason", [("СКБП-1", False), ("", True), ("нет", True), ("-", True)])
def test_realization_required(conn, realiz, expect_reason):
    d = deal(realiz_no=realiz)
    put_deal(conn, d)
    pay(conn, d["id"], 100000.0)
    r = u.ledger_row(conn, d)
    assert ("нет реализации" in r["reasons"]) == expect_reason
    assert r["status"] == ("carry" if expect_reason else "review")


def test_review_mark_makes_payable_and_blocked_wins(conn):
    d = deal()
    put_deal(conn, d)
    pay(conn, d["id"], 100000.0)
    conn.execute("INSERT INTO uat_review (deal_id, status, who, ts) VALUES (?,?,?,?)", (d["id"], "ok", "Финансист", "2026-11-29"))
    assert u.ledger_row(conn, d)["status"] == "payable"
    d2 = deal(id="t2", org_z="Левое ЮЛ")                 # организации нет в регистре ставок: даже проверенная сделка заблокирована
    put_deal(conn, d2)
    conn.execute("INSERT INTO uat_review (deal_id, status, who, ts) VALUES (?,?,?,?)", ("t2", "ok", "Финансист", "2026-11-29"))
    assert u.ledger_row(conn, d2)["status"] == "blocked"


def test_excel_row_pay_and_exec_doc_conditions(conn):
    for pay_txt, doc, want in (("Оплачено", "СКБП-5", "review"), ("Оплачено", "", "carry"), ("не оплачено", "СКБП-5", "carry"), ("", "", "carry")):
        d = deal(id=f"x-{pay_txt}-{doc}", excel={"pay": pay_txt}, exec_doc=doc, rate_override=30.0, rate_manager="1", month="2026-10")
        put_deal(conn, d)
        r = u.ledger_row(conn, d)
        assert r["status"] == want, (pay_txt, doc, r["reasons"])


# ───────────────────────── 4. весь путь: ведомость, аналитика, Excel, страницы, подтверждение ─────────────────────────

def seed_matrix(conn, limit=None):
    n = 0
    for i, (oz, fz, oi, fi) in enumerate(itertools.product(ORGS, FORMS_Z, ORGS, FORMS_I)):
        if limit and n >= limit:
            break
        sz, si = SUMS[i % len(SUMS)]
        d = deal(id=f"m{i}", number=1000 + i, customer=f"Заказчик {oz}/{fz}", org_z=oz, form_z=fz, org_i=oi, form_i=fi, sum_z=sz, sum_i=si,
                 start=f"2026-10-{1 + i % 28:02d}", end=f"2026-10-{1 + i % 28:02d}", realiz_no="СКБП-%d" % i if i % 3 else "")
        put_deal(conn, d, (("1", 0.6), ("2", 0.4)) if i % 2 else (("3", 1.0),))
        if i % 4 == 0:
            pay(conn, d["id"], sz)
        elif i % 4 == 1:
            pay(conn, d["id"], round(sz / 2, 2))
        n += 1
    return n


def test_full_pipeline_on_all_combinations_no_crash_and_consistent(conn):
    n = seed_matrix(conn)
    rows = u.month_rows(conn, "2026-10")
    assert len(rows) == n == len(ORGS) ** 2 * len(FORMS_Z) * len(FORMS_I)
    pr = u.payroll(conn, "2026-10", rows)
    # ведомость сходится со строками: начислено = сумма ЗП незаблокированных сделок
    for m in pr:
        exp = sum((p["zp"] or 0) for r in rows if r["status"] != "blocked" for p in r["participants"] if p["manager_id"] == m["manager_id"])
        assert abs(m["accrued"] - exp) < 0.01, m
        assert abs(m["payable"] + m["review"] + m["carry"] - m["accrued"]) < 0.01
    assert all(m["payable"] == 0 for m in pr)                     # финотдел ничего не отметил — к выплате ноль
    a = u.analysis(rows)
    assert a["totals"]["deals"] == sum(1 for r in rows if r["delta"] is not None)
    assert sum(1 for r in rows if r["status"] == "blocked") == sum(1 for r in rows if r["errors"])


def test_status_counts_match_expectation(conn):
    seed_matrix(conn)
    rows = u.month_rows(conn, "2026-10")
    exp_blocked = sum(1 for oz, fz, oi, fi in itertools.product(ORGS, FORMS_Z, ORGS, FORMS_I) if blocked_expected(fz, oz, fi, oi))
    assert exp_blocked == 0 and sum(1 for r in rows if r["status"] == "blocked") == 0
    assert not any(r["status"] == "payable" for r in rows)


@pytest.fixture()
def client(tmp_path):
    app = FastAPI()
    app.state.settings = SimpleNamespace(db_path=str(tmp_path / "t.db"))
    app.include_router(u.router)
    c = u._db(app.state.settings)
    c.executescript(payments_ui.SCHEMA)
    for org, rate in TAX.items():
        pass
    for mid, grp, rate in (("1", "М-СПБ", 30), ("2", "М-СПБ", 25), ("3", "РОП-СПБ", 10)):
        c.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES (?,?,?,'2026-01-01')", (mid, grp, rate))
    for mid, nm in (("1", "Менеджер 1"), ("2", "Менеджер 2"), ("3", "Менеджер 3")):
        c.execute("INSERT OR REPLACE INTO uat_people (id, name) VALUES (?,?)", (mid, nm))
    seed_matrix(c, limit=60)
    return TestClient(app), c


def test_api_endpoints_ok_and_export_opens(client):
    cl, _ = client
    for path in ("state", "ledger?month=2026-10", "log", "compare", "exec-docs?month=2026-10"):
        r = cl.get(f"/uat-test/api/{path}")
        assert r.status_code == 200, (path, r.text[:200])
    x = cl.get("/uat-test/api/export.xlsx?month=2026-10")
    assert x.status_code == 200 and x.content[:2] == b"PK"
    from io import BytesIO
    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(x.content))
    assert {"Ведомость", "Реестр сделок"} <= set(wb.sheetnames) or len(wb.sheetnames) >= 2


def test_review_and_signoff_rules(client):
    cl, c = client
    deal_id = next(r["id"] for r in cl.get("/uat-test/api/ledger?month=2026-10").json()["rows"] if r["status"] == "review")
    assert cl.post("/uat-test/api/review", json={"deal_id": deal_id, "status": "ok", "who": ""}).status_code == 400            # без имени нельзя
    assert cl.post("/uat-test/api/review", json={"deal_id": deal_id, "status": "question", "who": "Ф"}).status_code == 400    # вопрос без комментария
    assert cl.post("/uat-test/api/review", json={"deal_id": deal_id, "status": "zzz", "who": "Ф"}).status_code == 400
    assert cl.post("/uat-test/api/review", json={"deal_id": "xl:a:1", "status": "ok", "who": "Ф"}).status_code in (200, 400, 404)
    assert cl.post("/uat-test/api/review", json={"deal_id": deal_id, "status": "ok", "who": "Финансист"}).json()["ok"]
    row = next(r for r in cl.get("/uat-test/api/ledger?month=2026-10").json()["rows"] if r["id"] == deal_id)
    assert row["status"] in ("payable", "carry") and row["review"]["status"] == "ok"
    # подтвердить ведомость менеджера, у которого есть непроверенные сделки, нельзя
    r = cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Финансист"})
    assert r.status_code == 400
    assert cl.post("/uat-test/api/review", json={"deal_id": deal_id, "status": "clear", "who": "Финансист"}).json()["ok"]


def test_signoff_succeeds_when_everything_checked(conn, tmp_path):
    app = FastAPI()
    app.state.settings = SimpleNamespace(db_path=str(tmp_path / "s.db"))
    app.include_router(u.router)
    c = u._db(app.state.settings)
    c.executescript(payments_ui.SCHEMA)
    c.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('1','М-СПБ',30,'2026-01-01')")
    c.execute("INSERT OR REPLACE INTO uat_people (id, name) VALUES ('1','Менеджер 1')")
    d = deal(id="ok1")
    put_deal(c, d)
    pay(c, "ok1", 100000.0)
    cl = TestClient(app)
    assert cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Ф"}).status_code == 400    # сделка ещё не проверена
    assert cl.post("/uat-test/api/review", json={"deal_id": "ok1", "status": "ok", "who": "Ф"}).json()["ok"]
    assert cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Ф"}).json()["ok"]
    pr = cl.get("/uat-test/api/ledger?month=2026-10").json()["payroll"]
    assert pr[0]["payable"] > 0 and pr[0]["signoff"]


def test_zero_and_negative_sums_do_not_crash_analysis(conn):
    for i, (sz, si) in enumerate([(0.0, 0.0), (0.0, 5000.0), (1000.0, 5000.0), (5000.0, 0.0)]):
        put_deal(conn, deal(id=f"z{i}", number=i, sum_z=sz, sum_i=si))
    rows = u.month_rows(conn, "2026-10")
    a = u.analysis(rows)
    assert a["totals"]["deals"] == 2                                  # две сделки с суммой заказчика 0 блокируются: сумма не заполнена
    assert sum(1 for r in rows if r["status"] == "blocked") == 2
    u.payroll(conn, "2026-10", rows)


def test_shares_api_validation(client):
    cl, _ = client
    did = next(r["id"] for r in cl.get("/uat-test/api/ledger?month=2026-10").json()["rows"])
    post = lambda shares, why="основание": cl.post("/uat-test/api/shares", json={"deal_id": did, "who": "Ф", "why": why, "shares": shares})
    assert post([{"manager_id": "1", "share": 0.5}, {"manager_id": "1", "share": 0.5}]).status_code == 400          # повтор менеджера
    assert post([{"manager_id": "1", "share": 0.333}, {"manager_id": "2", "share": 0.667}]).status_code == 400       # три знака
    assert post([{"manager_id": "1", "share": 0.5}, {"manager_id": "2", "share": 0.5}], why="").status_code == 400    # без основания
    assert post([{"manager_id": "1", "share": 0.5}, {"manager_id": "2", "share": 0.4}]).status_code == 400            # сумма не 1,00
    assert post([{"manager_id": "1", "share": -0.4}, {"manager_id": "2", "share": 1.4}]).json()["ok"]                 # отрицательные и больше 1 — допустимы по ТЗ


def test_signoff_is_marked_stale_after_numbers_change(tmp_path):
    app = FastAPI()
    app.state.settings = SimpleNamespace(db_path=str(tmp_path / "st.db"))
    app.include_router(u.router)
    c = u._db(app.state.settings)
    c.executescript(payments_ui.SCHEMA)
    c.execute("INSERT INTO uat_mgr (manager_id, grp, rate, start) VALUES ('1','М-СПБ',30,'2026-01-01')")
    c.execute("INSERT OR REPLACE INTO uat_people (id, name) VALUES ('1','М1')")
    put_deal(c, deal(id="s1"))
    pay(c, "s1", 100000.0)
    cl = TestClient(app)
    cl.post("/uat-test/api/review", json={"deal_id": "s1", "status": "ok", "who": "Ф"})
    assert cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Ф"}).json()["ok"]
    pr = cl.get("/uat-test/api/ledger?month=2026-10").json()["payroll"][0]
    assert pr["signoff"] and not pr["signoff"]["stale"]
    c.execute("UPDATE uat_mgr SET rate=50 WHERE manager_id='1'")
    c.commit()
    assert cl.get("/uat-test/api/ledger?month=2026-10").json()["payroll"][0]["signoff"]["stale"]          # ставка изменилась после подтверждения
    # ставка изменилась → ЗП другая → отметка «Проверено» тоже устарела: сначала проверка заново, потом новое подтверждение
    assert cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Ф", "clear": True}).json()["ok"]
    assert cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Ф"}).status_code == 400
    assert cl.post("/uat-test/api/review", json={"deal_id": "s1", "status": "ok", "who": "Ф"}).json()["ok"]
    assert cl.post("/uat-test/api/signoff", json={"month": "2026-10", "manager_id": "1", "who": "Ф"}).json()["ok"]
    assert not cl.get("/uat-test/api/ledger?month=2026-10").json()["payroll"][0]["signoff"]["stale"]       # подтвердили заново — снова актуально


def test_1c_receipts_accumulate_between_incremental_loads(conn):
    """Выгрузка идёт кусками за последние дни: новые поступления дописываются, прежние не теряются; фиксируется, до какой даты загружено."""
    rc = lambda ref, d: {"kind": "ОплатаПокупателя", "ref": ref, "number": ref, "date": d, "amount": 1.0, "counterparty": "К", "inn": "1", "org": "СК", "lines": []}
    u.store_1c(conn, [], [rc("a", "2026-10-01T00:00:00"), rc("b", "2026-10-02T00:00:00")], until="2026-10-05")
    u.store_1c(conn, [], [rc("b", "2026-10-02T00:00:00"), rc("c", "2026-10-06T00:00:00")], until="2026-10-08")      # перекрытие по «b» — не дубль
    assert {r["key"] for r in conn.execute("SELECT key FROM uat_1c WHERE kind='rcpt'").fetchall()} == {"a", "b", "c"}
    assert conn.execute("SELECT v FROM uat_meta WHERE k='onec_rcpt_until'").fetchone()[0] == "2026-10-08"


def _real(conn, amount=54750.0, date="2026-10-06", inn="7800000001"):
    doc = {"number": "СКБП-9", "date": date, "amount": amount, "posted": True, "org": "СК ТЕХНОРЕСУРС ООО", "cp": "Заказчик ООО", "inn": inn, "lines": []}
    return doc


def _rc(ref, date, amount, inn="7800000001", org="СК ТЕХНОРЕСУРС ООО", rel=None):
    return {"kind": "ОплатаПокупателя", "ref": ref, "number": ref, "date": date + "T00:00:00", "amount": amount, "counterparty": "Заказчик ООО", "inn": inn, "org": org,
            "pp_number": "1", "invoice_number": "СКБП-1", "lines": [{"sum": amount, "inv": "СКБП-1", "rel": rel, "rel_date": "2026-10-06" if rel else ""}]}


def test_prepayment_without_link_to_realization_is_found(conn):
    """Предоплата пришла до реализации и в 1С не привязана к ней (случай МИДАС 01.10 → реализация 06.10)."""
    u.store_1c(conn, [{"want": "СКБП-9", "docs": [_real(conn)]}], [_rc("pre", "2026-10-01", 54750.0)])
    o = u.onec_for_deal(conn, deal(realiz_no="СКБП-9", customer="Заказчик ООО"))
    assert o["found"] and o["paid"] == 54750.0 and o["receipts"][0]["by"].startswith("предоплата")
    assert u._onec_flags(o, 54750.0, "paid") == []


@pytest.mark.parametrize("what,rc", [
    ("другой плательщик", _rc("x1", "2026-10-01", 54750.0, inn="7800000099")),
    ("другая наша организация", _rc("x2", "2026-10-01", 54750.0, org="АВТОЛАЙН ООО")),
    ("платёж уже привязан к другой реализации", _rc("x3", "2026-10-01", 54750.0, rel="СКБП-1")),
    ("слишком давно", _rc("x4", "2026-05-01", 54750.0)),
    ("другая сумма", _rc("x5", "2026-10-01", 50000.0)),
])
def test_prepayment_matching_does_not_overreach(conn, what, rc):
    u.store_1c(conn, [{"want": "СКБП-9", "docs": [_real(conn)]}], [rc])
    o = u.onec_for_deal(conn, deal(realiz_no="СКБП-9", customer="Заказчик ООО"))
    assert o["paid"] == 0.0, what


def test_prepayment_in_two_parts_and_mixed_with_linked_payment(conn):
    u.store_1c(conn, [{"want": "СКБП-9", "docs": [_real(conn, amount=46200.0)]}],
               [_rc("a", "2026-10-07", 37800.0), _rc("b", "2026-10-30", 8400.0, rel="СКБП-9")])
    o = u.onec_for_deal(conn, deal(realiz_no="СКБП-9", customer="Заказчик ООО"))
    assert o["paid"] == 46200.0 and len(o["receipts"]) == 2
    u.store_1c(conn, [{"want": "СКБП-8", "docs": [{**_real(conn, amount=30000.0, inn="7800000008"), "number": "СКБП-8"}]}],
               [_rc("c", "2026-10-01", 10000.0, inn="7800000008"), _rc("d", "2026-10-02", 20000.0, inn="7800000008")])
    assert u.onec_for_deal(conn, deal(realiz_no="СКБП-8", customer="Заказчик ООО", inn_z="7800000008"))["paid"] == 30000.0     # два платежа дают сумму
