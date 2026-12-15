"""Закрытие периода сделки: расчёты, перенос остатка, режим показа, повторы (26.11.2026)."""
import sqlite3
from types import SimpleNamespace

import pytest

from app import period_close as pc


def pay(pid, amount, when="2026-11-20T10:00:00.000+03:00", direction="income", status="executed"):
    return {"id": str(pid), "attributes": {"amount": str(amount), "direction": direction, "status": status, "operation-accounted-at": when}}


# ───────────── ваш пример ─────────────

def test_owner_example_500k_paid_60_hours_at_3500():
    f = pc.facts({"custom-11379": 60, "custom-83": 3500}, pc.paid_income([pay(1, 500000)]))
    assert f["sum_z"] == 210000 and f["paid"] == 500000 and f["balance"] == 290000
    assert pc.decide(f["balance"]) == ("surplus", 290000.0)
    assert pc.plan_split([pay(1, 500000)], 290000) == [{"id": "1", "amount": 290000.0, "whole": False}]


@pytest.mark.parametrize("hours,rate,paid,kind,amount", [
    (60, 3500, 500000, "surplus", 290000),
    (60, 3500, 210000, "zero", 0),
    (60, 3500, 150000, "debt", 60000),
    (0, 3500, 100000, "surplus", 100000),        # часов нет, деньги есть
    (60, 3500, 0, "debt", 210000),               # оплат нет вообще
    (12.5, 1800, 22500.00, "zero", 0),
    (7.5, 1234.56, 10000, "surplus", 740.80),    # копейки
])
def test_balance_kinds(hours, rate, paid, kind, amount):
    f = pc.facts({"custom-11379": hours, "custom-83": rate}, paid)
    assert pc.decide(f["balance"]) == (kind, pytest.approx(amount))


def test_missing_hours_or_rate_means_unknown_not_zero():
    assert pc.decide(pc.facts({"custom-83": 3500}, 100000)["balance"]) == ("unknown", 0.0)
    assert pc.decide(pc.facts({"custom-11379": 10}, 100000)["balance"]) == ("unknown", 0.0)


def test_only_executed_income_counts():
    ps = [pay(1, 1000), pay(2, 500, status="not_executed"), pay(3, 700, direction="outcome"), pay(4, 300, status="overdue")]
    assert pc.paid_income(ps) == 1000


# ───────────── какие платежи переезжают ─────────────

def test_split_takes_newest_payments_first_and_cuts_one():
    ps = [pay(1, 300000, "2026-11-01T10:00:00.000+03:00"), pay(2, 200000, "2026-11-10T10:00:00.000+03:00")]
    assert pc.plan_split(ps, 290000) == [{"id": "2", "amount": 200000.0, "whole": True}, {"id": "1", "amount": 90000.0, "whole": False}]


def test_split_exact_whole_payment():
    ps = [pay(1, 100000, "2026-11-01T10:00:00.000+03:00"), pay(2, 50000, "2026-11-10T10:00:00.000+03:00")]
    assert pc.plan_split(ps, 50000) == [{"id": "2", "amount": 50000.0, "whole": True}]
    assert pc.plan_split(ps, 150000) == [{"id": "2", "amount": 50000.0, "whole": True}, {"id": "1", "amount": 100000.0, "whole": True}]


def test_split_ignores_unexecuted_and_outcome_and_refuses_more_than_available():
    ps = [pay(1, 1000), pay(2, 5000, status="not_executed"), pay(3, 7000, direction="outcome")]
    assert pc.plan_split(ps, 400) == [{"id": "1", "amount": 400.0, "whole": False}]
    with pytest.raises(ValueError, match="платежей на 1000"):
        pc.plan_split(ps, 1500)


def test_split_total_always_equals_amount():
    import random
    for _ in range(200):
        ps = [pay(i, round(random.uniform(1, 90000), 2), f"2026-11-{i + 1:02d}T10:00:00.000+03:00") for i in range(random.randint(1, 6))]
        total = round(sum(float(p["attributes"]["amount"]) for p in ps), 2)
        amount = round(random.uniform(0.01, total), 2)
        assert round(sum(m["amount"] for m in pc.plan_split(ps, amount)), 2) == amount


# ───────────── новая сделка ─────────────

PARENT = {"attributes": {"number": 66877, "customs": {
    "custom-77": "СПб, пр-кт Славы", "custom-83": 3500.0, "custom-84": ["СК Техноресурс"], "custom-98": 1130931, "custom-99": 2750.0,
    "custom-102": ["СК Техноресурс"], "custom-103": ["БН"], "custom-11914": ["БН с НДС"], "custom-16356": "7729702280", "custom-16357": "7810937348",
    "custom-11379": 60.0, "custom-11384": 60.0, "custom-11912": "2026-11-16T00:00:00.000+03:00", "custom-11913": "2026-11-22T00:00:00.000+03:00",
    "custom-26749": "651", "custom-26750": "2026-11-22T00:00:00.000+03:00"}}}


def test_child_deal_copies_conditions_and_resets_hours_and_documents():
    b = pc.child_payload(PARENT, "P1", {"company": "C1", "contact": None, "responsible": "U1", "source": "S1", "stage_category": "19",
                                         "transport_type": "2", "org_detail": None})
    cu = b["data"]["attributes"]["customs"]
    assert cu["custom-83"] == 3500.0 and cu["custom-99"] == 2750.0 and cu["custom-98"] == 1130931 and cu["custom-77"] == "СПб, пр-кт Славы"
    assert cu["custom-16356"] == "7729702280" and cu["custom-16357"] == "7810937348" and cu["custom-11914"] == ["БН с НДС"]
    assert "custom-11379" not in cu and "custom-11384" not in cu and "custom-26749" not in cu and "custom-26750" not in cu and "custom-11913" not in cu
    assert cu["custom-11912"].startswith("2026-11-23T00:00:00") and "Продолжение сделки №66877" in cu["custom-26751"]
    r = b["data"]["relationships"]
    assert r["stage"]["data"]["id"] == "119" and r["company"]["data"]["id"] == "C1" and r["responsible"]["data"]["id"] == "U1"
    assert "contact" not in r and "org-detail" not in r


def test_child_start_falls_back_to_today_without_parent_end():
    parent = {"attributes": {"number": 1, "customs": {"custom-83": 100.0}}}
    assert pc.child_payload(parent, "P", {})["data"]["attributes"]["customs"]["custom-11912"][:2] == "20"


# ───────────── обработка вебхука (режим показа) ─────────────

class CRM:
    def __init__(self, stage="173", hours=60, rate=3500, payments=None, docs=None):
        self.stage, self.payments, self.docs = stage, payments if payments is not None else [pay(1, 500000)], docs or []
        self.hours, self.rate = hours, rate
        self.writes = []

    def get(self, path, **kw):
        parts = path.split("/")
        if len(parts) == 2 and parts[0] == "deals":
            cu = {}
            if self.hours is not None: cu["custom-11379"] = self.hours
            if self.rate is not None: cu["custom-83"] = self.rate
            return {"data": {"id": parts[1], "attributes": {"number": 66877, "customs": cu},
                             "relationships": {"stage": {"data": {"type": "deal-stages", "id": self.stage}}}}}
        if path.endswith("/invoice-payments"):
            return {"data": self.payments, "meta": {"record-count": len(self.payments)}}
        if path.endswith("/companies"):
            return {"data": [{"attributes": {"name": "АО «ГСТ»"}}]}
        if path.endswith("/transports"):
            return {"data": [{"attributes": {"brand": "Экскаватор 22 т", "customs": {}}, "relationships": {}}], "included": []}
        if path.endswith("/documents"):
            return {"data": self.docs}
        raise AssertionError(path)

    def patch(self, *a, **k): self.writes.append(("patch", a)); return {}
    def post(self, *a, **k): self.writes.append(("post", a)); return {}


@pytest.fixture()
def env(tmp_path):
    conn = pc.connect_db(sqlite3.connect(str(tmp_path / "p.db")))
    return SimpleNamespace(conn=conn, sent=[], s=SimpleNamespace(period_upd_auto=False, period_create_deal=False, period_transfer=False))


def run(env, crm):
    return pc.process(env.conn, env.s, crm, "D1", notify=env.sent.append)


def test_show_mode_reports_owner_example_and_writes_nothing(env):
    crm = CRM()
    text = run(env, crm)
    assert crm.writes == []
    assert "ПОКАЗ" in text and "Период закрыт" in text and "60 ч × 3 500 ₽ = 210 000 ₽" in text
    assert "Оплачено по сделке: 500 000 ₽; остаток 290 000 ₽" in text and "Переплату 290 000 ₽ перенесу" in text and "платёж №1: 290 000 ₽ (делю)" in text
    assert "Новая сделка (этап «Новая»): не создаётся (выключено)" in text and env.sent == [text]


def test_debt_is_reported_with_status(env):
    text = run(env, CRM(payments=[pay(1, 150000)]))
    assert "остаток −60 000 ₽" in text and "ДОЛГ клиента 60 000 ₽" in text and "«ДОЛГ !!!»" in text


def test_zero_balance(env):
    assert "Остаток нулевой" in run(env, CRM(payments=[pay(1, 210000)]))


def test_work_finished_creates_no_new_deal_and_does_not_promise_carry_over(env):
    text = run(env, CRM(stage="6523"))
    assert "Работа завершена" in text and "Новая сделка не создаётся (работа завершена)" in text
    assert "остаётся на сделке (новой сделки нет)" in text and "перенесу в новую сделку" not in text


def test_finished_with_debt_keeps_debt_on_the_deal(env):
    text = run(env, CRM(stage="6523", payments=[pay(1, 100000)]))
    assert "новой сделки нет, долг остаётся на этой сделке" in text and "«ДОЛГ !!!»" in text


def test_unallocated_payments_of_the_client_are_flagged(env):
    env.conn.executescript("INSERT INTO pay_cache (id, amount, direction, status, deal_id, payer_inn) VALUES "
                           "('1', 100000, 'income', 'not_executed', NULL, '7729702280'),"
                           "('2', 50000, 'income', 'not_executed', NULL, '7729702280'), ('3', 9999, 'income', 'not_executed', NULL, '7700000000'),"
                           "('4', 7777, 'income', 'executed', 'D5', '7729702280');")
    class WithInn(CRM):
        def get(self, path, **kw):
            r = super().get(path, **kw)
            if len(path.split("/")) == 2: r["data"]["attributes"]["customs"]["custom-16356"] = "7729702280"
            return r
    text = run(env, WithInn(payments=[]))
    assert "2 платежей без сделки на 150 000 ₽" in text and "сначала разнесите" in text


@pytest.mark.parametrize("stage", ["119", "15770", "", "11823"])
def test_other_stages_are_ignored(env, stage):
    assert "пропуск" in run(env, CRM(stage=stage)) and env.sent == []


def test_same_closing_is_processed_once(env):
    run(env, CRM())
    assert "уже обработан" in run(env, CRM()) and len(env.sent) == 1


def test_closing_again_after_other_stage_is_new_event(env):
    run(env, CRM(stage="173"))
    run(env, CRM(stage="6523"))
    assert len(env.sent) == 2           # другой этап — другое событие


def test_missing_hours_is_a_warning_not_a_guess(env):
    text = run(env, CRM(hours=None))
    assert "Не хватает «Часы З» или «Ставка З»" in text and "Переплату" not in text


def test_report_without_report_file_says_so(env):
    assert "рапорта во вкладке «Файлы» нет" in run(env, CRM())
    env.conn.execute("DELETE FROM period_closings"); env.conn.commit()
    assert "рапорт найден" in run(env, CRM(docs=[{"attributes": {"name": "Рапорт.pdf", "download-link": "http://x"}}]))


def test_incomplete_payment_list_fails_loudly_and_unlocks(env):
    class Cut(CRM):
        def get(self, path, **kw):
            r = super().get(path, **kw)
            if path.endswith("/invoice-payments"): r["meta"] = {"record-count": 99}
            return r
    out = run(env, Cut())
    assert out.startswith("ошибка") and "Проверьте вручную" in env.sent[-1]
    assert env.conn.execute("SELECT status FROM period_closings").fetchone()[0] == "failed"


def test_state_is_recorded(env):
    run(env, CRM())
    row = env.conn.execute("SELECT status, mode, hours, rate, sum_z, paid, balance FROM period_closings").fetchone()
    assert row == ("shown", "show", 60.0, 3500.0, 210000.0, 500000.0, 290000.0)


# ───────────── сторож ─────────────

class StageCRM(CRM):
    """CRM со списком сделок этапа «Период закрыт» (по 50 на страницу) и разными сделками."""
    def __init__(self, in_stage):
        super().__init__()
        self.in_stage = list(in_stage)
        self.listed = []

    def get(self, path, **kw):
        if path.startswith("deal-stages/"):
            stage = path.split("/")[1]
            self.listed.append(stage)
            page = int(kw.get("page[number]", 1))
            rows = self.in_stage[(page - 1) * 50: page * 50]
            return {"data": [{"id": i} for i in rows], "meta": {"record-count": len(self.in_stage)}}
        return super().get(path, **kw)


def test_sweep_first_run_only_remembers_existing_closings(env):
    crm = StageCRM([str(i) for i in range(1, 119)])            # 118 уже закрытых, три страницы
    out = pc.sweep(env.conn, env.s, crm, env.sent.append)
    assert "запомнил 118" in out and env.sent == []
    assert env.conn.execute("SELECT count(*) FROM period_closings WHERE status='baseline'").fetchone()[0] == 118
    assert crm.listed == ["173", "173", "173"], "этап «Работа завершена» (55 тысяч сделок) не листается"


def test_sweep_picks_up_new_closing_once(env):
    crm = StageCRM(["1", "2"])
    pc.sweep(env.conn, env.s, crm, env.sent.append)
    crm.in_stage.append("3")
    out = pc.sweep(env.conn, env.s, crm, env.sent.append)
    assert "новых 1" in out and len(env.sent) == 1 and "ПОКАЗ" in env.sent[0]
    assert "новых 0" in pc.sweep(env.conn, env.s, crm, env.sent.append) and len(env.sent) == 1


def test_sweep_does_not_duplicate_what_webhook_already_processed(env):
    crm = StageCRM(["1"])
    pc.sweep(env.conn, env.s, crm, env.sent.append)
    crm.in_stage.append("3")
    pc.process(env.conn, env.s, CRM(), "3", notify=env.sent.append)         # вебхук успел раньше
    n = len(env.sent)
    pc.sweep(env.conn, env.s, crm, env.sent.append)
    assert len(env.sent) == n


def test_deal_that_left_stage_and_returned_is_a_new_event(env):
    crm = StageCRM(["1", "2"])
    pc.sweep(env.conn, env.s, crm, env.sent.append)
    crm.in_stage.remove("2")
    assert "ушло с этапа 1" in pc.sweep(env.conn, env.s, crm, env.sent.append)
    crm.in_stage.append("2")
    assert "новых 1" in pc.sweep(env.conn, env.s, crm, env.sent.append)


def test_old_finished_rows_are_cleaned_after_30_days(env):
    env.conn.execute("INSERT INTO period_closings (deal_id, stage_id, created_at, status) VALUES ('9','6523','2020-01-01T00:00:00+00:00','shown')")
    env.conn.commit()
    pc.sweep(env.conn, env.s, StageCRM([]), env.sent.append); pc.sweep(env.conn, env.s, StageCRM([]), env.sent.append)
    assert env.conn.execute("SELECT count(*) FROM period_closings WHERE stage_id='6523'").fetchone()[0] == 0


def test_owner_copy_not_duplicated_when_manager_is_owner(monkeypatch):
    from app import period_close as pc
    assert pc._same_as_owner(type("S", (), {"period_notify_user": "42"})(), 42)
    assert not pc._same_as_owner(type("S", (), {"period_notify_user": "42"})(), 7)
    assert not pc._same_as_owner(type("S", (), {"period_notify_user": ""})(), 42) and not pc._same_as_owner(type("S", (), {"period_notify_user": "42"})(), None)
