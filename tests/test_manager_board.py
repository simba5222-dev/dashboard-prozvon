"""Личный дашборд менеджера (03.12.2026): план звонков, задачи, заявки, сделки, проблемные места."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app import main, manager_board as mb
from app.db import connect, init_schema

DAY = "2026-12-03"


@pytest.fixture(autouse=True)
def fresh_cache():
    mb._cache.clear()


@pytest.fixture()
def conn(tmp_path):
    c = connect(str(tmp_path / "d.db"))
    init_schema(c)
    from app import coach
    coach.ensure_tables(c)
    c.execute("INSERT INTO managers (vats_login, display_name, synergy_user, plan_calls, active, dept, is_demo) VALUES ('кудрин','Кудрин Иван','8691',60,1,'прозвон',0)")
    for i, (d, dur) in enumerate([("out", 90), ("out", 5), ("out", 40), ("in", 30)]):
        c.execute("INSERT INTO calls (uid, vats_login, client_phone, direction, status, started_at, local_date, local_hour, duration_sec, fetched_at, is_demo) VALUES (?,?,?,?,?,?,?,10,?,'x',0)",
                  (f"u{i}", "кудрин", f"+7900000000{i}", d, "x", f"2026-12-03T10:0{i}:00", DAY, dur))
    c.execute("INSERT INTO order_index (order_id, number, responsible_id, equipment, stage_kind, created_at, updated_at, fetched_at) VALUES ('1','110640','8691','Нерудка','opened','2026-12-03T13:26:00+03:00','x','x')")
    c.execute("INSERT INTO order_index (order_id, number, responsible_id, equipment, stage_kind, created_at, updated_at, fetched_at) VALUES ('2','110000','8691','Каток','opened','2026-12-02T13:26:00+03:00','x','x')")
    bad = {"relevant": True, "summary": "разговор", "skills": {"decision": 0, "tone": 2}, "bad": [{"what": "не узнал, кто решает", "quote": "всё хорошо", "better": "Кто у вас решает?"}], "lost_chance": True, "attention": ""}
    c.execute("INSERT INTO coach_calls VALUES ('u0','кудрин',?,?,'m','x')", (DAY, json.dumps(bad, ensure_ascii=False)))
    c.execute("INSERT INTO coach_calls VALUES ('u2','кудрин',?,?,'m','x')", (DAY, json.dumps({"relevant": False})))
    c.commit()
    return c


S = SimpleNamespace(plan_calls_per_day=120, talk_threshold_sec=15)


class FakeClient:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def get(self, path, **kw):
        self.calls.append((path, kw))
        if self.fail:
            raise RuntimeError("CRM недоступна")
        if path == "diaries":
            if "filter[initiator-id]" in kw:
                return {"data": [{"attributes": {"created-at": f"{DAY}T10:00:00+03:00"}}, {"attributes": {"created-at": f"{DAY}T11:00:00+03:00"}}, {"attributes": {"created-at": "2026-12-01T11:00:00+03:00"}}]}
            if kw.get("filter[status]") == "overdue":
                return {"meta": {"record-count": 3}, "data": [{"attributes": {"name": "Позвонить", "due-date": "2026-12-01T10:00:00"}, "relationships": {"contact": {"data": {"id": "5"}}}}],
                        "included": [{"type": "contacts", "id": "5", "attributes": {"as-string": "Иван"}}]}
            return {"meta": {"record-count": 4}}
        if path == "deals":
            def d(stage, tt, upd):
                return {"attributes": {"name": "д", "updated-at": upd}, "relationships": {"stage": {"data": {"type": "deal-stages", "id": stage}}, "transport-type": {"data": {"type": "transport-types", "id": tt}} if tt else {"data": None}}}
            return {"data": [d("1", "7", f"{DAY}T09:00:00+03:00"), d("1", "7", f"{DAY}T09:00:00+03:00"), d("2", "8", f"{DAY}T09:00:00+03:00"), d("3", "7", f"{DAY}T09:00:00+03:00"), d("1", "7", "2026-11-01T09:00:00+03:00")],
                    "included": [{"type": "deal-stages", "id": "1", "attributes": {"name": "Работаем", "kind": None}}, {"type": "deal-stages", "id": "2", "attributes": {"name": "Выиграна", "kind": "won"}},
                                 {"type": "deal-stages", "id": "3", "attributes": {"name": "Период закрыт", "kind": None}}, {"type": "transport-types", "id": "7", "attributes": {"name": "Каток"}}]}
        raise AssertionError(path)


def test_plan_and_deviation(conn):
    b = mb.build(conn, S, "кудрин", DAY)
    c = b["calls"]
    assert (c["made"], c["plan"], c["diff"], c["left"], c["talks"], c["short"], c["incoming"]) == (3, 60, -57, 57, 2, 1, 1)


def test_tasks_deals_orders(conn):
    b = mb.build(conn, S, "кудрин", DAY, FakeClient())
    assert b["tasks"]["made"] == 2 and b["tasks"]["overdue"] == 3 and b["tasks"]["open"] == 4 and b["tasks"]["late"][0]["client"] == "Иван"
    assert b["deals"]["count"] == 2 and b["deals"]["by_equipment"] == [("Каток", 2)]       # закрытые и вчерашние не считаются
    assert b["orders"]["count"] == 1 and b["orders"]["rows"][0]["equipment"] == "Нерудка"   # вчерашняя заявка не в счёт


def test_crm_failure_does_not_break_page(conn):
    b = mb.build(conn, S, "кудрин", DAY, FakeClient(fail=True))
    assert b["tasks"] is None and b["deals"] is None and b["crm_error"] and b["calls"]["made"] == 3


def test_problems_highlight_quote_and_better(conn):
    p = mb.build(conn, S, "кудрин", DAY)["problems"]
    assert p["analysed"] == 1 and len(p["calls"]) == 1 and p["lost"] == 1
    assert p["calls"][0]["bad"][0]["better"] == "Кто у вас решает?" and p["weak"] == [("узнал, кто решает", 1)]


def test_page_renders_board_without_owner_links(conn):
    mgr = {"display_name": "Кудрин Иван"}
    html = main.TEMPLATES.env.get_template("manager.html").render(
        request=SimpleNamespace(url=SimpleNamespace(path="/kudrin"), query_params={}), base="/dashboard", version="t", settings=None, demo=False, sources_ready=True, manager_view=True,
        day=DAY, manager=mgr, vats_login="кудрин", calls=[], card_fields=[], threshold=15, board=mb.build(conn, S, "кудрин", DAY, FakeClient()), prev_day="2026-12-02", next_day="2026-12-04")
    for text in ("из 60", "-57", "Проблемные места", "Кто у вас решает?", "Нерудка", "Каток — 2", "просрочено"):
        assert text in html
    assert "/call/" not in html


def test_manual_plan_survives_collector_sync(conn):
    from app.db import upsert_manager
    upsert_manager(conn, vats_login="кудрин", display_name="Кудрин Иван", synergy_user="8691", plan_calls=None, dept="прозвон")
    assert conn.execute("SELECT plan_calls FROM managers WHERE vats_login='кудрин'").fetchone()[0] == 60
