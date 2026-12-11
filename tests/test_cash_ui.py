"""Наличные: привязка приходов из группы к сделкам — настоящая запись в Synergy (через подставную CRM): оплата, залог с меткой, дельта с приходом «Часы З × Ставка З»,
защита от двойного нажатия и повторов, отмена только своих платежей. Метки залога/дельты не входят в оплату сделки (app/pay_rules.py)."""
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import cash_ui as cu
from app import pay_rules

DEALS = {
    "77": {"number": 66923, "name": "Сделка Цитадель", "customs": {"custom-30778": 10000.0, "custom-11983": 82000.0, "custom-11379": 8.0, "custom-83": 2900.0, "custom-11914": ["Нал"], "custom-84": ["ИП "]}, "company": "5", "org": "9"},
    "78": {"number": 66924, "name": "Без часов", "customs": {"custom-30778": 0, "custom-11983": 50000.0, "custom-11914": ["Нал"], "custom-84": ["ИП "]}, "company": "5", "org": "9"},
    "79": {"number": 66925, "name": "Безнал СК", "customs": {"custom-30778": 0, "custom-11983": 40000.0, "custom-11379": 4.0, "custom-83": 10000.0, "custom-11914": ["БН с НДС"], "custom-84": ["СК Техноресурс"]}, "company": "5", "org": "9"},
}


class FakeCrm:
    def __init__(self):
        self.payments: dict[str, dict] = {}
        self.posts, self.patches, self.deleted = [], [], []
        self.fail_on: int | None = None      # на каком по счёту создании вернуть 422
        self.seq = 5000

    def get(self, path, **kw):
        if path.startswith("deals/") and "/" not in path[6:]:
            d = DEALS[path.split("/")[1]]
            inc = [{"type": "companies", "id": d["company"], "attributes": {"name": "ЦИТАДЕЛЬ"}}]
            return {"data": {"id": path.split("/")[1], "attributes": {"number": d["number"], "name": d["name"], "customs": d["customs"]},
                             "relationships": {"company": {"data": {"type": "companies", "id": d["company"]}}, "org-detail": {"data": {"type": "org-details", "id": d["org"]}}}}, "included": inc}
        if path.startswith("invoice-payments/"):
            return {"data": {"id": path.split("/")[1], "attributes": self.payments[path.split("/")[1]]}}
        raise AssertionError(path)

    def post_once(self, path, body):
        self.posts.append(body)
        if self.fail_on is not None and len(self.posts) == self.fail_on:
            raise httpx.HTTPStatusError("422", request=httpx.Request("POST", "http://x"), response=httpx.Response(422, text='{"errors":"плохой тип"}'))
        self.seq += 1
        self.payments[str(self.seq)] = dict(body["data"]["attributes"])
        return {"data": {"id": str(self.seq)}}

    def patch(self, path, body):
        self.patches.append((path, body))
        self.payments[path.split("/")[1]].update(body["data"]["attributes"])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = SimpleNamespace(db_path=str(tmp_path / "t.db"), cash_bind_mode="live", cash_bank_id="7", cash_since="2026-12-01", max_token="t", max_api="x")
    app = FastAPI()
    app.state.settings = s
    app.include_router(cu.router)
    crm, tails = FakeCrm(), []
    monkeypatch.setattr(cu, "_client", lambda settings: crm)
    monkeypatch.setattr(cu, "deal_payments", lambda cl, deal_id: [{"id": i, "attributes": a} for i, a in crm.payments.items() if a.get("_deal") == deal_id] or [])
    monkeypatch.setattr(cu, "_queue_tail", lambda conn, settings, pid, deals, invs: tails.append(deals))
    monkeypatch.setattr(cu, "_delete", lambda cl, path: (crm.deleted.append(path), crm.payments.pop(path.split("/")[1], None), 204)[2])
    # _create_payment: настоящая функция ходит в post_once подставной CRM
    c = TestClient(app)
    conn = sqlite3.connect(s.db_path)
    conn.execute("CREATE TABLE zalogi_cash (msg_id INTEGER PRIMARY KEY, received_at TEXT, amount REAL, kind TEXT, way TEXT, cashier TEXT, text TEXT, manager TEXT, replied_at TEXT, purpose TEXT, op_type TEXT, customer TEXT, executor TEXT, pay_way TEXT, loaded_at TEXT)")
    rows = [(101, "2026-12-01T10:00", 24750, "Приход", "", "Никита", "Приход 24 750", "Быков", "", "Оплата за аренду экскаватора", "Оплата", "ЦИТАДЕЛЬ", "частник"),
            (102, "2026-12-01T11:00", 30000, "Приход", "", "Никита", "Приход 30 000", "Егоров", "", "Залог за 2 смены автокрана", "Залог", "ГЕО-МАСТЕР", "Висмут"),
            (103, "2026-12-01T12:00", 3500, "Приход", "", "Никита", "Приход 3 500", "Лэхтиков", "", "Дельта за переработку", "Дельта", "ИТР", "частник"),
            (104, "2026-12-01T13:00", 46000, "Приход", "", "Никита", "Приход 46 000", "Быков", "", "Возврат залога за 2 смены", "Возврат залога", "ГЛОБУС", "К"),
            (105, "2026-12-01T14:00", 7000, "Приход", "", "Никита", "Приход 7 000", "", "", "", "", "", ""),
            (50, "2026-11-20T10:00", 99999, "Приход", "", "Никита", "Приход старый", "Быков", "", "Оплата давняя", "Оплата", "X", "Y")]
    conn.executemany("INSERT INTO zalogi_cash (msg_id, received_at, amount, kind, way, cashier, text, manager, replied_at, purpose, op_type, customer, executor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    ops = {o["msg_id"]: o for o in c.get("/payments/cash/api/ops").json()["rows"]}
    # подставная CRM помечает платежи сделкой, чтобы _existing находил их по метке
    orig = crm.post_once
    def post(path, body):
        r = orig(path, body)
        crm.payments[r["data"]["id"]]["_deal"] = body["data"]["relationships"]["deal"]["data"]["id"]
        return r
    crm.post_once = post
    return c, ops, crm, tails, s


def bind(c, oid, deal="77"):
    return c.post(f"/payments/cash/api/{oid}/bind", json={"deal": {"id": deal, "client": "ЦИТАДЕЛЬ"}, "user": "Помощник"})


def test_group_receipts_loaded_from_cash_since_only(env):
    c, ops, *_ = env
    assert sorted(ops) == [101, 102, 103, 104, 105]                      # старый приход 20.11 в привязку не попал
    assert ops[105]["op_type"] == "Не определён" and ops[101]["op_type"] == "Оплата" and ops[103]["op_type"] == "Дельта"


def test_payment_created_in_crm_like_normal_payment(env):
    c, ops, crm, tails, _ = env
    r = bind(c, ops[101]["id"])
    assert r.status_code == 200 and len(crm.posts) == 1
    a, rel = crm.posts[0]["data"]["attributes"], crm.posts[0]["data"]["relationships"]
    assert a["payment-type"] == "cash" and a["status"] == "executed" and a["direction"] == "income" and a["amount"] == 24750
    assert a["description"].startswith("[нал group101]") and "[ЗАЛОГ]" not in a["description"] and a["operation-accounted-at"] == "2026-12-01T10:00:00.000+03:00"
    assert rel["deal"]["data"]["id"] == "77" and rel["payer"]["data"]["id"] == "5" and rel["receiver"]["data"]["id"] == "9"
    assert pay_rules.counts_as_paid(a) and tails == [["77"]]            # «Сумма платежей» пересчитывается в фоне
    assert r.json()["effect"]["paid_after"] == 34750


def test_double_click_creates_one_payment(env):
    c, ops, crm, *_ = env
    assert bind(c, ops[101]["id"]).status_code == 200
    assert bind(c, ops[101]["id"]).status_code == 400 and len(crm.posts) == 1


def test_deposit_marked_not_paid_then_offset_makes_it_paid(env):
    c, ops, crm, tails, _ = env
    r = bind(c, ops[102]["id"]).json()
    a = crm.posts[0]["data"]["attributes"]
    assert "[ЗАЛОГ]" in a["description"] and not pay_rules.counts_as_paid(a) and r["effect"]["counts_as_payment"] is False and r["effect"]["paid_after"] == 10000
    assert c.post(f"/payments/cash/api/{ops[102]['id']}/offset").status_code == 200
    pid = next(iter(crm.payments))
    assert "[ЗАЛОГ]" not in crm.payments[pid]["description"] and "залог зачтён в оплату" in crm.payments[pid]["description"] and pay_rules.counts_as_paid(crm.payments[pid])
    assert c.post(f"/payments/cash/api/{ops[102]['id']}/offset").status_code == 400     # второй раз нечего зачитывать
    assert len(tails) == 2


def test_delta_creates_record_and_income_hours_times_rate(env):
    c, ops, crm, *_ = env
    r = bind(c, ops[103]["id"])
    assert r.status_code == 200 and len(crm.posts) == 2
    rec, inc = (p["data"]["attributes"] for p in crm.posts)
    assert rec["amount"] == 3500 and "[ДЕЛЬТА]" in rec["description"] and not pay_rules.counts_as_paid(rec)      # сама дельта в оплату не входит
    assert inc["amount"] == 23200.0 and "Приход по дельте" in inc["description"] and pay_rules.counts_as_paid(inc)     # 8 ч × 2 900
    assert "[нал group103 приход]" in inc["description"] and "[нал group103]" not in inc["description"]                  # метки не путаются
    assert r.json()["effect"]["paid_after"] == 33200


def test_delta_refused_before_any_write_when_no_hours_or_rate(env):
    c, ops, crm, *_ = env
    r = bind(c, ops[103]["id"], "78")
    assert r.status_code == 400 and "Часы З" in r.json()["error"] and crm.posts == []
    assert next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[103]["id"])["status"] == "new"


def test_synergy_refusal_returns_to_new_and_shows_reason(env):
    c, ops, crm, *_ = env
    crm.fail_on = 1
    r = bind(c, ops[101]["id"])
    assert r.status_code == 400 and "422" in r.json()["error"] and "плохой тип" in r.json()["error"]
    assert next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[101]["id"])["status"] == "new"      # можно повторить


def test_partial_delta_failure_keeps_record_and_undo_cleans_it(env):
    c, ops, crm, *_ = env
    crm.fail_on = 2                                                       # запись создана, приход CRM отклонила
    r = bind(c, ops[103]["id"])
    assert r.status_code == 400
    o = next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[103]["id"])
    assert o["status"] == "partial" and "приход не создан" in o["note"] and len(crm.payments) == 1
    assert bind(c, ops[103]["id"]).status_code == 400                    # пока не отменили, повторно привязать нельзя
    assert c.post(f"/payments/cash/api/{ops[103]['id']}/undo").status_code == 200 and crm.payments == {}


def test_undo_deletes_only_our_payments(env):
    c, ops, crm, tails, _ = env
    bind(c, ops[101]["id"])
    assert c.post(f"/payments/cash/api/{ops[101]['id']}/undo").status_code == 200 and crm.payments == {} and len(crm.deleted) == 1
    assert next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[101]["id"])["status"] == "new"
    bind(c, ops[101]["id"])
    pid = next(iter(crm.payments))
    crm.payments[pid]["description"] = "Чужой платёж без нашей метки"      # платёж подменили в CRM
    r = c.post(f"/payments/cash/api/{ops[101]['id']}/undo")
    assert r.status_code == 400 and "не наш" in r.json()["error"] and pid in crm.payments


def test_retry_after_unknown_answer_does_not_duplicate(env):
    c, ops, crm, *_ = env
    crm.payments["777"] = {"description": "[нал group101] Оплата за аренду экскаватора", "_deal": "77", "amount": 24750}      # прошлая попытка всё же дошла до CRM
    assert bind(c, ops[101]["id"]).status_code == 200 and crm.posts == []         # нашли по метке, второй не создаём


def test_deposit_return_and_undefined_not_bindable_until_kind_chosen(env):
    c, ops, crm, *_ = env
    assert bind(c, ops[104]["id"]).status_code == 400 and bind(c, ops[105]["id"]).status_code == 400 and crm.posts == []
    assert c.post(f"/payments/cash/api/{ops[105]['id']}/kind", json={"kind": "Оплата", "user": "П"}).status_code == 200
    assert c.post(f"/payments/cash/api/{ops[105]['id']}/kind", json={"kind": "Мусор"}).status_code == 400
    assert bind(c, ops[105]["id"]).status_code == 200 and len(crm.posts) == 1


def test_late_manager_explanation_fills_undefined_kind(env):
    c, ops, *_ = env
    conn = sqlite3.connect(env[4].db_path)
    conn.execute("UPDATE zalogi_cash SET op_type='Залог', manager='Быков', purpose='Залог за кран' WHERE msg_id=105"); conn.commit()
    o = next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["msg_id"] == 105)
    assert o["op_type"] == "Залог" and o["manager"] == "Быков"


def test_switch_off_blocks_writes(env):
    c, ops, crm, _, s = env
    s.cash_bind_mode = "off"
    r = bind(c, ops[101]["id"])
    assert r.status_code == 400 and "выключена" in r.json()["error"] and crm.posts == []


def test_pay_rules():
    ok = {"direction": "income", "status": "executed", "description": "обычный платёж"}
    assert pay_rules.counts_as_paid(ok)
    assert not pay_rules.counts_as_paid({**ok, "description": "[нал group1] [ЗАЛОГ] Залог"}) and not pay_rules.counts_as_paid({**ok, "description": "[нал group2] [ДЕЛЬТА] x"})
    assert pay_rules.counts_as_paid({**ok, "description": "[нал group1] (залог зачтён в оплату) Залог"})
    assert not pay_rules.counts_as_paid({**ok, "status": "not_executed"}) and not pay_rules.counts_as_paid({**ok, "direction": "outcome"})


def test_recount_and_period_close_ignore_deposit_and_delta_marks(monkeypatch):
    from app import payments_ui as pu
    from app import period_close as pc
    P = lambda i, amount, desc="": {"id": i, "attributes": {"direction": "income", "status": "executed", "amount": amount, "description": desc, "operation-accounted-at": f"2026-12-0{i}T10:00:00"}}
    pays = [P(1, 1000), P(2, 30000, "[нал group2] [ЗАЛОГ] Залог"), P(3, 3500, "[нал group3] [ДЕЛЬТА] x"), P(4, 51200, "[нал group3 приход] Приход по дельте")]
    patched = []
    monkeypatch.setattr(pu, "deal_payments", lambda cl, deal_id: pays)
    cl = SimpleNamespace(patch=lambda path, body: patched.append(body["data"]["attributes"]["customs"]))
    assert pu._recount_deal(cl, "77") == 52200.0 and patched == [{pu.FIELD_PAID: 52200.0}]            # 1 000 + 51 200: залог и сама дельта не считаются
    assert pc.paid_income(pays) == 52200.0
    assert [p["id"] for p in pays if pay_rules.counts_as_paid(p["attributes"])] == [1, 4]


def test_leftover_test_rows_are_purged(env):
    c, ops, *_ = env
    conn = sqlite3.connect(env[4].db_path)
    conn.execute("INSERT INTO cash_ops (src, msg_id, received_at, amount, op_type) VALUES ('test', -1, '2026-12-01T09:00', 1, 'Оплата')"); conn.commit()
    rows = c.get("/payments/cash/api/ops").json()["rows"]
    assert all(o["src"] == "group" for o in rows) and len(rows) == 5


def test_skip_unskip_and_single_page(env):
    c, ops, crm, *_ = env
    oid = ops[101]["id"]
    assert c.post(f"/payments/cash/api/{oid}/skip", json={"reason": "внесено вручную", "user": "П"}).status_code == 200
    o = next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == oid)
    assert o["status"] == "skipped" and "внесено вручную" in o["note"]
    assert bind(c, oid).status_code == 400 and crm.posts == []        # пропущенный приход привязать нельзя, пока не вернули в работу
    assert c.post(f"/payments/cash/api/{oid}/unskip").status_code == 200 and c.post(f"/payments/cash/api/{oid}/unskip").status_code == 400
    assert c.get("/payments/cash", headers={"x-forwarded-prefix": "/dashboard"}).status_code == 200
    r = c.get("/payments/cash/bind", headers={"x-forwarded-prefix": "/dashboard"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/payments/cash"


def test_cash_deal_rule_ignores_case_and_spaces():
    assert cu.is_cash_deal("Нал", "ИП ") and cu.is_cash_deal(" НАЛ", "ип") and not cu.is_cash_deal("БН с НДС", "ИП") and not cu.is_cash_deal("Нал", "СК Техноресурс") and not cu.is_cash_deal(None, None)


def test_non_cash_deal_refused_without_confirmation_and_logged_with_it(env):
    c, ops, crm, *_ = env
    r = c.post(f"/payments/cash/api/{ops[101]['id']}/bind", json={"deal": {"id": "79"}, "user": "П"})
    assert r.status_code == 400 and "не наличная" in r.json()["error"] and "БН с НДС" in r.json()["error"] and crm.posts == []
    assert next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[101]["id"])["status"] == "new"
    r = c.post(f"/payments/cash/api/{ops[101]['id']}/bind", json={"deal": {"id": "79"}, "user": "П", "force": True})
    assert r.status_code == 200 and len(crm.posts) == 1
    o = next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[101]["id"])
    assert "не НАЛ/ИП" in o["note"] and "БН с НДС" in o["note"]
    assert bind(c, ops[102]["id"]).status_code == 200            # наличная сделка привязывается без подтверждений


def _pool():
    mk = lambda i, num, f, o, **kw: {"id": i, "number": num, "created": f"2026-11-{10 + int(i):02d}", "name": kw.get("name", "Эвакуатор"), "form_z": f, "org_z": o, "client": kw.get("client", "Иванов Иван (контакт, компания в сделке не указана)"),
                                      "phone": kw.get("phone", ""), "address": kw.get("address", ""), "total": kw.get("total", 11000.0), "left": kw.get("left", 11000.0), "paid": 0, "manager": kw.get("manager", "Быков С.")}
    return [mk("1", 66910, "Нал", "ИП", phone="+79111234567", total=24750.0, left=24750.0), mk("2", 66911, "Нал", "СК Техноресурс", client="Петров"), mk("3", 66912, "Нал", "ИП ", client="Сидоров Пётр", address="Кудрово, ул. Набережная"),
            mk("4", 66913, "Нал", "Бастион"), mk("5", 66914, "Нал", "ИП", client="Кузнецов", phone="+79215550000")]


def test_deal_search_goes_straight_to_cash_deals_without_company(env, monkeypatch):
    c, *_ = env
    monkeypatch.setattr(cu, "_client", lambda s: object())
    monkeypatch.setattr(cu, "_recent_cash_deals", lambda cl: _pool())
    d = c.get("/payments/cash/api/deals").json()                                      # без поиска: последние наличные (НАЛ + ИП)
    assert [x["id"] for x in d["deals"]] == ["5", "3", "1"] and d["hidden"] == 2 and d["scanned"] == 5 and all(x["cash"] for x in d["deals"])
    assert [x["id"] for x in c.get("/payments/cash/api/deals?q=сидоров").json()["deals"]] == ["3"]                       # по фамилии
    assert [x["id"] for x in c.get("/payments/cash/api/deals?q=5550000").json()["deals"]] == ["5"]                       # по части телефона
    assert [x["id"] for x in c.get("/payments/cash/api/deals?q=66910").json()["deals"]] == ["1"]                         # по номеру сделки
    assert [x["id"] for x in c.get("/payments/cash/api/deals?q=кудрово набережная").json()["deals"]] == ["3"]            # по адресу, несколько слов
    assert c.get("/payments/cash/api/deals?q=несуществует").json()["deals"] == []
    d = c.get("/payments/cash/api/deals?amount=24750").json()["deals"]               # сделка с суммой, равной приходу, идёт первой и помечена
    assert d[0]["id"] == "1" and d[0]["amount_match"] is True and not d[1]["amount_match"]


def test_deal_search_all_mode_is_by_company(env, monkeypatch):
    c, *_ = env
    assert c.get("/payments/cash/api/deals?all=1&q=ab").json()["deals"] == []

    class Cl:
        def get(self, path, **kw):
            assert path == "companies"
            return {"data": [{"id": "5", "attributes": {"name": "ЦИТАДЕЛЬ"}}]}
    mk = lambda i, f, o: {"id": i, "created": "2026-11-01", "name": "d" + i, "form_z": f, "org_z": o}
    monkeypatch.setattr(cu, "_client", lambda s: Cl())
    monkeypatch.setattr(cu, "_company_deals", lambda cl, cid, sums, limit=25: [mk("1", "Нал", "ИП"), mk("2", "БН", "СК Техноресурс")])
    d = c.get("/payments/cash/api/deals?all=1&q=цитадель").json()
    assert {x["id"]: x["cash"] for x in d["deals"]} == {"1": True, "2": False}


def test_recent_cash_deals_asks_crm_for_cash_form_only(monkeypatch):
    from app import payments_ui as pu
    calls = []

    class Cl:
        def get(self, path, **kw):
            calls.append(kw)
            rows = [{"id": str(i), "attributes": {"number": 100 + i, "name": "Эвакуатор", "created-at": "2026-11-20T10:00:00", "customs": {"custom-11914": ["Нал"], "custom-84": ["ИП "]}},
                     "relationships": {"contact": {"data": {"type": "contacts", "id": "8"}}}} for i in range(3)]
            return {"data": rows, "included": [{"type": "contacts", "id": "8", "attributes": {"as-string": "Иванов Иван", "mobile-phone": "+79990001122"}}]}
    pu._RAW.pop(("cashdeals",), None)
    res = cu._recent_cash_deals(Cl())
    assert len(res) == 3 and len(calls) == 1 and calls[0]["filter[custom-11914]"] == "Нал"                 # отбор по форме оплаты делает CRM
    assert res[0]["client"].startswith("Иванов Иван") and res[0]["phone"] == "+79990001122" and res[0]["form_z"] == "Нал" and res[0]["org_z"] == "ИП"
    cu._recent_cash_deals(Cl())
    assert len(calls) == 1                                                                                 # вторая загрузка — из памяти


def test_split_between_deals_creates_part_payments_and_undo_removes_all(env):
    c, ops, crm, tails, _ = env
    oid = ops[101]["id"]          # 24 750
    ids = list(DEALS)[:2]
    body = {"deals": [{"id": ids[0], "amount": 10000}, {"id": ids[1], "amount": 14750}], "user": "Помощник", "force": True}
    r = c.post(f"/payments/cash/api/{oid}/bind", json=body)
    assert r.status_code == 200, r.text
    assert sorted(float(p["amount"]) for p in crm.payments.values()) == [10000.0, 14750.0]
    assert all("часть платежа" in p["description"] and p["receiver-bank-detail"] if False else "часть платежа" in p["description"] for p in crm.payments.values())
    assert crm.posts and "receiver-bank-detail" in crm.posts[0]["data"]["relationships"]
    assert c.post(f"/payments/cash/api/{oid}/undo").status_code == 200 and crm.payments == {}


def test_split_sum_must_equal_amount(env):
    c, ops, crm, *_ = env
    ids = list(DEALS)[:2]
    r = c.post(f"/payments/cash/api/{ops[101]['id']}/bind", json={"deals": [{"id": ids[0], "amount": 10000}, {"id": ids[1], "amount": 5000}], "user": "П", "force": True})
    assert r.status_code == 400 and "должна равняться" in r.json()["error"] and crm.payments == {}
