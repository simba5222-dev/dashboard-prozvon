"""Теневая копия на офисе: понятный отказ вместо ошибки 500 (02.12.2026), плашка на страницах, прогрев карточек не встаёт на удалённой компании."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app import payments_ui as pu
from app import shadow
from tests.test_cash_ui import bind, env  # noqa: F401  (стенд «наличных» с имитацией CRM)


# ───────────── ответ на «сохранить» ─────────────

def run(fn):
    resp = asyncio.run(pu._run(None, fn))
    return resp.status_code, json.loads(resp.body)


def blocked():
    raise shadow.ShadowWriteBlocked("теневой режим: PATCH app.synergycrm.ru запрещён")


def test_blocked_write_is_409_with_a_human_message_not_500():
    code, body = run(blocked)
    assert code == 409 and body["shadow"] is True
    assert "теневой режим" in body["error"] and "ничего не сохранилось" in body["error"] and "https://72-56-25-105.nip.io/dashboard/" in body["error"]
    assert "PATCH" not in body["error"] and "ShadowWriteBlocked" not in body["error"]          # технических подробностей человеку не показываем


def test_other_errors_keep_their_codes():
    def user():
        raise pu._UserError("Сумма больше остатка")

    def boom():
        raise RuntimeError("что-то сломалось")
    assert run(user) == (400, {"error": "Сумма больше остатка"})
    code, body = run(boom)
    assert code == 500 and "что-то сломалось" in body["error"]


def test_work_url_can_be_changed(monkeypatch):
    monkeypatch.setenv("DASH_SHADOW_WORK_URL", "https://pay.example/")
    assert "https://pay.example/" in shadow.user_message()


# ───────────── плашка ─────────────

def test_banner_only_in_shadow(monkeypatch):
    monkeypatch.delenv("DASH_SHADOW", raising=False)
    assert shadow.banner_html() == ""
    monkeypatch.setenv("DASH_SHADOW", "1")
    html = shadow.banner_html()
    assert "Тестовая копия" in html and "ничего не сохранится" in html and "nip.io/dashboard/" in html
    monkeypatch.setenv("DASH_SHADOW_WORK_URL", 'https://x/"><script>alert(1)</script>')
    assert "<script>" not in shadow.banner_html()                                                 # адрес из настройки экранируется


@pytest.mark.parametrize("name,templates", [("payments.html", "pu"), ("cash_bind.html", "pu"), ("invoices.html", "pu"), ("uat_test.html", "uat")])
def test_pages_show_banner_in_shadow_and_not_otherwise(monkeypatch, name, templates):
    from app import uat_test
    t = pu.TEMPLATES if templates == "pu" else uat_test.TEMPLATES
    ctx = dict(request=None, base="/x", mode="live", user="u", data={}, rows=[], realm="pay")
    monkeypatch.delenv("DASH_SHADOW", raising=False)
    plain = t.env.get_template(name).render(**ctx)
    monkeypatch.setenv("DASH_SHADOW", "1")
    shadowed = t.env.get_template(name).render(**ctx)
    assert "Тестовая копия" not in plain and "Тестовая копия" in shadowed
    assert shadowed.index("Тестовая копия") < shadowed.index("<div class=\"nav\"") if "<div class=\"nav\"" in shadowed else True      # плашка вверху страницы


# ───────────── прогрев карточек ─────────────

class Rows:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)


class FakeConn:
    def __init__(self, payers):
        self.payers = payers

    def execute(self, sql, params=()):
        if "pay_cache" in sql:
            return Rows([(p, "") for p in self.payers])
        return Rows([])


@pytest.fixture()
def warm(monkeypatch):
    calls = {"deals": [], "inv": []}
    state = {"fail": {}}

    def deals(cl, cid, *a, **kw):
        calls["deals"].append(cid)
        code = state["fail"].get(cid)
        if code:
            raise httpx.HTTPStatusError(str(code), request=httpx.Request("GET", "http://x"), response=httpx.Response(code))

    monkeypatch.setattr(pu, "_company_deals", deals)
    monkeypatch.setattr(pu, "_client_invoices", lambda cl, ids, *a, **kw: calls["inv"].append(ids[0]))
    monkeypatch.setattr(pu, "_RAW", {})
    monkeypatch.setattr(pu, "_GONE", set())
    return calls, state


def test_deleted_company_does_not_block_the_rest(warm):
    calls, state = warm
    state["fail"]["BAD"] = 404                                                                    # компании уже нет в CRM
    pu._warm(None, FakeConn(["BAD", "A", "B", "C"]))
    assert {"A", "B", "C"} <= set(calls["deals"]) and calls["inv"].count("A") == 1                # остальные прогреты в том же круге
    assert pu._GONE == {"BAD"}


def test_deleted_company_is_not_requested_again(warm):
    calls, state = warm
    state["fail"]["BAD"] = 404
    pu._warm(None, FakeConn(["BAD", "A"]))
    calls["deals"].clear()
    pu._warm(None, FakeConn(["BAD", "A"]))
    assert "BAD" not in calls["deals"]                                                            # следующий круг её не трогает: нет 2000 одинаковых ошибок


def test_temporary_failure_still_stops_the_cycle_and_is_retried_later(warm):
    calls, state = warm
    state["fail"]["A"] = 503
    with pytest.raises(httpx.HTTPStatusError):
        pu._warm(None, FakeConn(["A", "B"]))
    assert pu._GONE == set()                                                                      # 503 — не «компании нет»: попробуем ещё раз
    state["fail"].clear()
    pu._warm(None, FakeConn(["A", "B"]))
    assert "A" in calls["deals"]


# ───────────── наличные на теневой копии ─────────────

def test_cash_bind_in_shadow_stays_new_and_explains(env, monkeypatch):
    c, ops, crm, *_ = env

    def deny(path, body):
        raise shadow.ShadowWriteBlocked("теневой режим: POST app.synergycrm.ru запрещён")
    monkeypatch.setattr(crm, "post_once", deny)
    r = bind(c, ops[101]["id"])
    assert r.status_code == 409 and r.json()["shadow"] is True and "ничего не сохранилось" in r.json()["error"]
    row = next(o for o in c.get("/payments/cash/api/ops").json()["rows"] if o["id"] == ops[101]["id"])
    assert row["status"] == "new"                                                                 # не «частично, проверьте в CRM»: ничего не создано
