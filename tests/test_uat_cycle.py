"""УАТ-Тест: полный цикл от сделки менеджера до подтверждения ведомости финансистом (проверка 29.11.2026).

CRM — имитация Synergy (tests/fake_synergy.py): в боевую CRM ничего не пишется. Дашборд читает сделку тем же кодом, что и в жизни
(load_deal), дальше идут настоящие страницы-ручки через TestClient: ставки, доли, проверка финотдела, подтверждение ведомости, Excel.
Платежи 1С, реализации и документы исполнителя поступают так же, как их кладут боевые таймеры: в pay_cache и uat_1c.
"""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import payments_ui, uat_test as u
from tests.fake_synergy import FakeSynergy

M = "2026-10"


class Crm(FakeSynergy):
    def get(self, path, **params):
        r = super().get(path, **params)
        parts = path.strip("/").split("/")
        if parts[0] == "deals" and len(parts) == 2 and "company" in (params.get("include") or ""):
            c = self.deals[parts[1]]["rel"].get("company")
            if c:
                r["included"] = [{"type": "companies", "id": c, "attributes": self.companies[c]}]
        return r


def customs(**over):
    c = {u.F["sum_z"]: 100000.0, u.F["org_z"]: ["СК Техноресурс"], u.F["form_z"]: ["БН"], u.F["sum_i"]: 80000.0, u.F["org_i"]: ["СК Техноресурс"],
         u.F["form_i"]: ["БН"], u.F["inn_z"]: "7800000001", u.F["start"]: "2026-10-12", u.F["end"]: "2026-10-12", "custom-98": "5001", "custom-16357": "7800000002"}
    c.update(over)
    return c


@pytest.fixture()
def env(tmp_path, monkeypatch):
    crm = Crm()
    crm.users = {"11": {"first-name": "Иван", "last-name": "Сибиряков"}, "12": {"first-name": "Сергей", "last-name": "Никитин"},
                 "13": {"first-name": "Михаил", "last-name": "Ткачевин"}}
    crm.companies = {"C1": {"name": "ООО Заказчик"}, "5001": {"name": "ИП Исполнитель"}}
    crm.add_deal("90001", 66001, customs(), rel={"company": "C1", "responsible": "11"})
    crm.link("performers", "90001", {"id": "12", "type": "users"})
    app = FastAPI()
    app.state.settings = SimpleNamespace(db_path=str(tmp_path / "c.db"))
    app.include_router(u.router)
    monkeypatch.setattr(u, "_client", lambda s: crm)
    conn = u._db(app.state.settings)
    conn.executescript(payments_ui.SCHEMA)
    conn.commit()
    return SimpleNamespace(crm=crm, cl=TestClient(app), conn=conn, app=app)


def api(env, method, path, **kw):
    return getattr(env.cl, method)(f"/uat-test/api/{path}", **kw)


def row(env, did="90001"):
    return next(r for r in api(env, "get", f"ledger?month={M}").json()["rows"] if r["id"] == did)


def row_any(env, did="90001"):
    """Сделка в любом месяце: без дат она попадает в месяц загрузки, а не пропадает из реестра."""
    for m in api(env, "get", f"ledger?month={M}").json()["months"]:
        for r in api(env, "get", f"ledger?month={m}").json()["rows"]:
            if r["id"] == did:
                return r
    raise AssertionError("сделка не найдена ни в одном месяце — пропала из реестра")


def load(env, ref="90001"):
    r = api(env, "post", "deals/add", json={"refs": ref, "who": "Ф"}).json()
    assert r["ok"] and not r["errors"], r
    return r


def rate(env, mid, grp="М-СПБ", pct=30):
    assert api(env, "post", "register", json={"kind": "mgr", "manager_id": mid, "grp": grp, "rate": pct, "start": "2026-01-01", "who": "Ф"}).json()["ok"]


def confirm(env, did="90001", kinds=("closing", "paid", "exec")):
    """Помощник подтвердил закрывающие, оплату и документы исполнителя."""
    for k in kinds:
        assert api(env, "post", "check", json={"deal_id": did, "kind": k, "status": "yes", "who": "Помощник"}).json()["ok"]


def payment(env, deal_id, amount, n=[100]):
    n[0] += 1
    env.conn.execute("INSERT INTO pay_cache (id, number, op_at, amount, direction, status, deal_id, doc1c) VALUES (?,?,?,?,?,?,?,?)",
                     (f"cy{n[0]}", n[0], "2026-10-20", amount, "income", "executed", deal_id, f"ПП-{n[0]}"))
    env.conn.commit()


# ───────────────────────── 1. штатный цикл, шаг за шагом ─────────────────────────

def test_full_cycle_happy_path(env):
    # 1. менеджер завёл сделку в CRM, финансист добавил её в УАТ-Тест
    load(env)
    r = row(env)
    assert r["customer"] == "ООО Заказчик" and r["exec_name"] == "ИП Исполнитель" and r["month"] == M
    assert [(p["name"], p["share"]) for p in r["participants"]] == [("Сибиряков Иван", 1.0), ("Никитин Сергей", 0.0)]   # ответственный 1,00, соисполнитель 0,00
    # 2. ставок ещё нет → расчёт заблокирован, причина названа
    assert r["status"] == "blocked" and "ставк" in r["errors"][0]
    # 3. финансист заполняет регистры
    rate(env, "11", pct=30)
    rate(env, "12", pct=25)
    r = row(env)
    assert not r["errors"] and r["delta"] > 0
    assert r["status"] == "carry" and {"нет оплаты от заказчика", "нет реализации"} <= set(r["reasons"])
    # 4. финансист делит доли с основанием
    assert api(env, "post", "shares", json={"deal_id": "90001", "who": "Ф", "why": "вели вдвоём",
                                            "shares": [{"manager_id": "11", "share": 0.6}, {"manager_id": "12", "share": 0.4}]}).json()["ok"]
    zp = row(env)["total_zp"]
    # 5. менеджер выставил реализацию в CRM → дашборд перечитал сделку
    env.crm.deals["90001"]["attributes"]["customs"]["custom-26749"] = "СКБП-777"
    load(env)
    r = row(env)
    assert "нет реализации" not in r["reasons"] and r["total_zp"] == zp                  # доли сохранились при перечитывании
    # 6. заказчик оплатил половину → всё равно перенос; потом оплатил остаток → на проверке
    payment(env, "90001", 50000.0)
    assert row(env)["status"] == "carry" and "оплата неполная" in row(env)["reasons"]
    payment(env, "90001", 50000.0)
    assert row(env)["status"] == "carry" and any("не подтверждено помощником" in x for x in row(env)["reasons"])     # деньги и реализация есть, но помощник ещё не сказал «да»
    confirm(env)
    r = row(env)
    assert r["status"] == "review" and not r["reasons"]
    # 7. финансист проверяет → к выплате; подтверждает ведомости обоих менеджеров
    assert api(env, "post", "review", json={"deal_id": "90001", "status": "ok", "who": "Финансист"}).json()["ok"]
    assert row(env)["status"] == "payable"
    for mid in ("11", "12"):
        assert api(env, "post", "signoff", json={"month": M, "manager_id": mid, "who": "Финансист"}).json()["ok"]
    pr = {m["manager_id"]: m for m in api(env, "get", f"ledger?month={M}").json()["payroll"]}
    assert pr["11"]["payable"] > 0 and pr["12"]["payable"] > 0 and not pr["11"]["signoff"]["stale"]
    assert abs(pr["11"]["payable"] + pr["12"]["payable"] - zp) < 0.02
    assert api(env, "get", f"export.xlsx?month={M}").status_code == 200


def test_reload_is_idempotent(env):
    for _ in range(3):
        load(env)
    assert env.conn.execute("SELECT COUNT(*) FROM uat_shares WHERE deal_id='90001'").fetchone()[0] == 2
    assert len(api(env, "get", f"ledger?month={M}").json()["rows"]) == 1


# ───────────────────────── 2. ошибки менеджера в CRM ─────────────────────────

@pytest.mark.parametrize("what,over,expect", [
    ("нет дат работ", {u.F["start"]: "", u.F["end"]: ""}, "дат"),
    ("форма оплаты заказчика не из справочника", {u.F["form_z"]: ["Карта"]}, "форма оплаты"),
    ("форма оплаты исполнителя пуста", {u.F["form_i"]: []}, "форма оплаты"),
    ("юрлицо не из регистра ставок налога", {u.F["org_z"]: ["Левое ЮЛ"]}, "налог"),
    ("юрлицо заказчика не заполнено", {u.F["org_z"]: []}, "организаци"),
])
def test_manager_mistakes_are_visible_and_block(env, what, over, expect):
    for m, p in (("11", 30), ("12", 25)):
        rate(env, m, pct=p)
    env.crm.deals["90001"]["attributes"]["customs"].update(over)
    load(env)
    r = row_any(env)
    assert r["status"] == "blocked", what
    assert expect in " ".join(r["errors"]).lower(), (what, r["errors"])


def test_empty_amount_is_not_silently_zero(env):
    """Менеджер не заполнил сумму заказчика: сделка не должна выглядеть как «всё в порядке с нулевой ЗП»."""
    for m, p in (("11", 30), ("12", 25)):
        rate(env, m, pct=p)
    env.crm.deals["90001"]["attributes"]["customs"][u.F["sum_z"]] = None
    load(env)
    r = row(env)
    assert r["status"] == "blocked" and any("сумм" in e.lower() for e in r["errors"]), r["errors"]


def test_no_responsible_blocks(env):
    env.crm.deals["90001"]["rel"]["responsible"] = None
    env.crm.links["performers"]["90001"] = []
    load(env)
    r = row(env)
    assert r["status"] == "blocked" and any("менеджер" in e.lower() for e in r["errors"])


# ───────────────────────── 3. изменения после проверки ─────────────────────────

def ready_and_reviewed(env):
    rate(env, "11", pct=30)
    rate(env, "12", pct=25)
    env.crm.deals["90001"]["attributes"]["customs"]["custom-26749"] = "СКБП-777"
    load(env)
    payment(env, "90001", 100000.0)
    confirm(env)
    assert api(env, "post", "review", json={"deal_id": "90001", "status": "ok", "who": "Финансист"}).json()["ok"]
    assert row(env)["status"] == "payable"


def test_amount_changed_in_crm_after_review_requires_recheck(env):
    ready_and_reviewed(env)
    env.crm.deals["90001"]["attributes"]["customs"][u.F["sum_i"]] = 20000.0        # менеджер «поправил» расходы после проверки
    load(env)
    r = row(env)
    assert r["status"] == "review", "после изменения суммы отметка «Проверено» должна сняться: деньги другие"
    assert any("изменил" in f["text"] for f in r["onec_flags"])


def test_executor_changed_in_crm_after_review_requires_recheck(env):
    ready_and_reviewed(env)
    env.crm.deals["90001"]["attributes"]["customs"]["custom-16357"] = "7800000099"
    env.crm.deals["90001"]["attributes"]["customs"]["custom-98"] = "5002"
    env.crm.companies["5002"] = {"name": "ООО Другой исполнитель"}
    load(env)
    assert row(env)["status"] == "review"


def test_payment_reversed_after_approval_goes_back_to_carry_and_marks_signoff(env):
    ready_and_reviewed(env)
    for mid in ("11", "12"):
        api(env, "post", "signoff", json={"month": M, "manager_id": mid, "who": "Финансист"})
    env.conn.execute("DELETE FROM pay_cache WHERE deal_id='90001'")             # платёж отозвали / разнесли иначе
    env.conn.commit()
    r = row(env)
    assert r["status"] == "carry"
    pr = {m["manager_id"]: m for m in api(env, "get", f"ledger?month={M}").json()["payroll"]}
    assert pr["11"]["signoff"]["stale"], "ведомость осталась «подтверждённой», хотя к выплате уже ноль"


def test_manager_replaced_in_crm_after_load_is_noticed(env):
    """В CRM ответственным поставили другого менеджера, а доли здесь остались у прежнего."""
    rate(env, "11")
    rate(env, "12")
    rate(env, "13")
    load(env)
    env.crm.deals["90001"]["rel"]["responsible"] = "13"
    env.crm.links["performers"]["90001"] = []
    load(env)
    r = row(env)
    names = {p["name"] for p in r["participants"]}
    assert any("состав" in f["text"].lower() for f in r["onec_flags"]), \
        "состав менеджеров в CRM изменился, а здесь прежние доли — расхождение осталось незамеченным"


# ───────────────────────── 4. права и порядок действий финансиста ─────────────────────────

def test_cannot_approve_blocked_or_unreviewed_and_names_required(env):
    rate(env, "11")
    rate(env, "12")
    env.crm.deals["90001"]["attributes"]["customs"]["custom-26749"] = "СКБП-777"
    load(env)
    payment(env, "90001", 100000.0)
    confirm(env)
    assert row(env)["status"] == "review"
    assert api(env, "post", "signoff", json={"month": M, "manager_id": "11", "who": "Ф"}).status_code == 400       # сделка не проверена
    assert api(env, "post", "review", json={"deal_id": "90001", "status": "ok", "who": ""}).status_code == 400
    assert api(env, "post", "review", json={"deal_id": "90001", "status": "ok", "who": "Ф"}).json()["ok"]
    assert row(env)["status"] == "payable"


def test_log_records_who_and_why(env):
    rate(env, "11")
    rate(env, "12")
    load(env)
    api(env, "post", "shares", json={"deal_id": "90001", "who": "Финансист Петрова", "why": "по рапорту",
                                     "shares": [{"manager_id": "11", "share": 0.5}, {"manager_id": "12", "share": 0.5}]})
    log = api(env, "get", "log").json()
    assert any("Петрова" in x["who"] and x["why"] == "по рапорту" for x in log)


# ───────────────────────── 5. роли и вход (nginx передаёт логин в X-Remote-User) ─────────────────────────

def as_user(env, login):
    c = TestClient(env.app, headers={"X-Remote-User": login})
    return c


def seed_users(env):
    for login, name, role in (("finance", "Финансовый менеджер", "finance"), ("rop", "РОП", "rop")):
        env.conn.execute("INSERT OR REPLACE INTO uat_users (login, name, role) VALUES (?,?,?)", (login, name, role))
    env.conn.commit()


def test_finance_can_work_and_journal_uses_login_not_typed_name(env):
    seed_users(env)
    load(env)
    fin = as_user(env, "finance")
    r = fin.post("/uat-test/api/register", json={"kind": "mgr", "manager_id": "11", "grp": "М-СПБ", "rate": 30, "start": "2026-01-01", "who": "Кто-то другой"})
    assert r.status_code == 200 and r.json()["ok"]
    log = fin.get("/uat-test/api/log").json()
    assert log[0]["who"] == "Финансовый менеджер (finance)", log[0]       # имя из логина; присланное страницей игнорируется


@pytest.mark.parametrize("login", ["rop", "nobody"])
def test_view_only_roles_cannot_change_anything(env, login):
    seed_users(env)
    load(env)
    c = as_user(env, login)
    writes = [("register", {"kind": "mgr", "manager_id": "11", "grp": "М-СПБ", "rate": 30, "start": "2026-01-01"}),
              ("review", {"deal_id": "90001", "status": "ok"}), ("signoff", {"month": M, "manager_id": "11"}),
              ("shares", {"deal_id": "90001", "why": "x", "shares": [{"manager_id": "11", "share": 1.0}]}),
              ("deal-no", {"deal_id": "90001", "deal_no": "1"}), ("deals/add", {"refs": "90001"}), ("deals/remove", {"deal_id": "90001"}),
              ("register/delete", {"kind": "mgr", "id": 1}), ("person", {"id": "11"}), ("deals/seed", {})]
    for path, body in writes:
        r = c.post(f"/uat-test/api/{path}", json={**body, "who": "Я"})
        assert r.status_code == 403, (path, r.status_code)
    assert env.conn.execute("SELECT COUNT(*) FROM uat_mgr").fetchone()[0] == 0 and env.conn.execute("SELECT COUNT(*) FROM uat_review").fetchone()[0] == 0
    for path in ("state", f"ledger?month={M}", "log", "me", f"exec-docs?month={M}", f"export.xlsx?month={M}"):       # просмотр доступен
        assert c.get(f"/uat-test/api/{path}").status_code == 200, path


def test_me_endpoint_reports_role_and_hides_user_list_from_non_owner(env):
    seed_users(env)
    fin = as_user(env, "finance").get("/uat-test/api/me").json()
    assert fin["role"] == "finance" and fin["can_write"] and fin["users"] == []
    own = as_user(env, "owner").get("/uat-test/api/me").json()
    assert own["role"] == "owner" and {u_["login"] for u_ in own["users"]} >= {"owner", "finance"}
    rop = as_user(env, "rop").get("/uat-test/api/me").json()
    assert rop["role"] == "rop" and not rop["can_write"]


def test_full_cycle_done_by_finance_user_leaves_signed_journal(env):
    seed_users(env)
    load(env)
    fin = as_user(env, "finance")
    for mid, pct in (("11", 30), ("12", 25)):
        assert fin.post("/uat-test/api/register", json={"kind": "mgr", "manager_id": mid, "grp": "М-СПБ", "rate": pct, "start": "2026-01-01"}).json()["ok"]
    env.crm.deals["90001"]["attributes"]["customs"]["custom-26749"] = "СКБП-777"
    assert fin.post("/uat-test/api/deals/add", json={"refs": "90001"}).json()["ok"]
    payment(env, "90001", 100000.0)
    assert fin.post("/uat-test/api/review", json={"deal_id": "90001", "status": "ok"}).json()["ok"]
    for mid in ("11", "12"):
        assert fin.post("/uat-test/api/signoff", json={"month": M, "manager_id": mid}).json()["ok"]
    rv = env.conn.execute("SELECT who FROM uat_review WHERE deal_id='90001'").fetchone()
    assert rv["who"] == "Финансовый менеджер (finance)"
    so = env.conn.execute("SELECT who FROM uat_signoff WHERE month=?", (M,)).fetchall()
    assert so and all(x["who"] == "Финансовый менеджер (finance)" for x in so)


# ───────────────────────── 5. проверка помощников: три «да» (15.12.2026) ──────────────

def ready_for_checks(env):
    rate(env, "11", pct=30)
    rate(env, "12", pct=25)
    env.crm.deals["90001"]["attributes"]["customs"]["custom-26749"] = "СКБП-777"
    load(env)
    payment(env, "90001", 100000.0)


def test_without_three_yes_deal_is_not_payable_even_if_finance_approved(env):
    ready_for_checks(env)
    assert api(env, "post", "review", json={"deal_id": "90001", "status": "ok", "who": "Финансист"}).json()["ok"]
    r = row(env)
    assert r["status"] == "carry" and set(r["checks"]) == {"closing", "paid", "exec"} and not r["checks_done"]
    confirm(env, kinds=("closing", "paid"))
    assert row(env)["status"] == "carry"                                  # двух из трёх мало
    confirm(env, kinds=("exec",))
    assert row(env)["status"] == "payable" and row(env)["checks_done"]


def test_helper_no_needs_comment_and_keeps_carry_then_clear(env):
    ready_for_checks(env)
    confirm(env)
    assert api(env, "post", "review", json={"deal_id": "90001", "status": "ok", "who": "Финансист"}).json()["ok"]
    assert row(env)["status"] == "payable"
    assert api(env, "post", "check", json={"deal_id": "90001", "kind": "exec", "status": "no", "who": "Помощник"}).status_code == 400    # «нет» без пояснения
    assert api(env, "post", "check", json={"deal_id": "90001", "kind": "exec", "status": "no", "comment": "акт не пришёл", "who": "Помощник"}).json()["ok"]
    r = row(env)
    assert r["status"] == "carry" and any("помощник: нет" in x for x in r["reasons"]) and r["checks"]["exec"]["manual"]["comment"] == "акт не пришёл"
    assert api(env, "post", "check", json={"deal_id": "90001", "kind": "exec", "status": "yes", "who": "Помощник"}).json()["ok"]
    assert row(env)["status"] == "payable"


def test_check_requires_name_known_deal_and_valid_input(env):
    ready_for_checks(env)
    assert api(env, "post", "check", json={"deal_id": "90001", "kind": "paid", "status": "yes", "who": ""}).status_code == 400
    assert api(env, "post", "check", json={"deal_id": "90001", "kind": "zzz", "status": "yes", "who": "П"}).status_code == 400
    assert api(env, "post", "check", json={"deal_id": "404", "kind": "paid", "status": "yes", "who": "П"}).status_code == 404
    confirm(env)
    assert api(env, "post", "check", json={"deal_id": "90001", "kind": "paid", "status": "clear", "who": "П"}).json()["ok"]
    assert not row(env)["checks_done"]


def test_auto_hints_reflect_payments_and_missing_docs(env):
    ready_for_checks(env)
    c = row(env)["checks"]
    assert c["paid"]["auto"] == "ok" and c["closing"]["auto"] in ("unknown", "ok") and c["exec"]["auto"] in ("no", "unknown")


# ───────────────────────── 6. реализация по ИНН и сумме, когда номера в сделке нет (15.12.2026) ──────────────

def put_inn_docs(env, docs, inn="7700000001"):
    env.conn.execute("INSERT OR REPLACE INTO uat_1c (kind, key, data) VALUES ('realinn', ?, ?)", (inn, json.dumps(docs, ensure_ascii=False)))
    env.conn.commit()


def customer_inn(env):
    return row(env)["inn_z"]


def test_realization_found_by_inn_and_sum_without_number(env):
    rate(env, "11", pct=30)
    rate(env, "12", pct=25)
    load(env)
    r = row(env)
    inn, s = r["inn_z"], r["sum_z"]
    assert inn and s and r["onec"] is None and "нет реализации" in r["reasons"]
    end = r["end"] or r["start"] or "2026-10-15"
    put_inn_docs(env, [{"number": "СКБП-900", "date": end[:10], "posted": True, "amount": s, "org": "СК ТЕХНОРЕСУРС ООО", "cp": "Заказчик", "inn": inn, "lines": []},
                       {"number": "СКБП-901", "date": end[:10], "posted": True, "amount": s + 500, "org": "", "cp": "Заказчик", "inn": inn, "lines": []}], inn=inn)
    r = row(env)
    assert r["onec"]["found"] and r["onec"]["number"] == "СКБП-900" and r["onec"]["auto"]
    assert "нет реализации" not in r["reasons"]
    assert any("найдена автоматически" in f["text"] for f in r["onec_flags"])
    assert r["checks"]["closing"]["auto"] == "ok"


def test_inn_match_is_not_guessed_when_ambiguous_or_wrong_period(env):
    rate(env, "11", pct=30)
    rate(env, "12", pct=25)
    load(env)
    r = row(env)
    inn, s = r["inn_z"], r["sum_z"]
    end = (r["end"] or r["start"] or "2026-10-15")[:10]
    doc = lambda n, d: {"number": n, "date": d, "posted": True, "amount": s, "org": "", "cp": "З", "inn": inn, "lines": []}
    put_inn_docs(env, [doc("А-1", end), doc("А-2", end)], inn=inn)
    r = row(env)
    assert not r["onec"]["found"] and "несколько" in r["onec"]["note"] and "нет реализации" in r["reasons"]
    put_inn_docs(env, [doc("А-3", "2020-01-01")], inn=inn)            # та же сумма, но за много лет до работ
    r = row(env)
    assert not r["onec"]["found"] and "нет реализации" in r["reasons"]


def test_inn_request_lists_only_deals_without_number(env):
    load(env)
    assert [x["inn"] for x in u.onec_inn_request(env.conn)] == [row(env)["inn_z"]]
    env.crm.deals["90001"]["attributes"]["customs"]["custom-26749"] = "СКБП-777"
    load(env)
    assert u.onec_inn_request(env.conn) == []
