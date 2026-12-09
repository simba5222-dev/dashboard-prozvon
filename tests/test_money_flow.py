"""Разноска платежей по сделкам и счетам, отмена, пересчёт суммы (проверка 26.11.2026).

Все сценарии идут на имитации Synergy (tests/fake_synergy.py): в боевую CRM ничего не пишется. Тест проверяет итоговое
состояние денег — сумма проведённых частей всегда равна исходному платежу, ничего не удваивается и не теряется.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from app import payments_ui as pu
from tests.fake_synergy import FakeSynergy, status_error


@pytest.fixture()
def env(tmp_path, monkeypatch):
    fake = FakeSynergy()
    settings = SimpleNamespace(db_path=str(tmp_path / "d.db"))
    monkeypatch.setattr(pu, "_client", lambda s: fake)
    monkeypatch.setattr(pu, "_delete", lambda cl, path: cl.delete(path))
    monkeypatch.setattr(pu, "_refresh_rows", lambda *a, **k: None)
    monkeypatch.setattr(pu, "_refresh_invoice_rows", lambda *a, **k: None)
    monkeypatch.setattr(pu, "deal_info", lambda *a, **k: {})
    monkeypatch.setattr(time, "sleep", lambda s: None)
    fake.settings = settings
    for d, n in (("D1", 101), ("D2", 102), ("D3", 103)):
        fake.add_deal(d, n)
    return fake


def alloc(env, pid, parts, user="Бухгалтер"):
    return pu._allocate(env.settings, pid, {"user": user, "parts": parts})


def part(deal, amount, invoice=None, number=None):
    return {"deal_id": deal, "amount": amount, "number": number or deal, "invoice_id": invoice or "", "invoice_number": "СКБП-1" if invoice else ""}


def executed_total(env, deal=None):
    return round(sum(p["attributes"]["amount"] for p in env.payments.values()
                     if p["attributes"]["status"] == "executed" and (deal is None or p["rel"]["deal"] == deal)), 2)


# ───────────── разноска ─────────────

def test_full_payment_to_one_deal(env):
    env.add_payment("1", 100000)
    res = alloc(env, "1", [part("D1", 100000)])
    p = env.payments["1"]
    assert p["rel"]["deal"] == "D1" and p["attributes"]["status"] == "executed" and p["attributes"]["amount"] == 100000
    assert len(env.payments) == 1 and res["rest"] == 0
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 100000


def test_split_across_three_deals_keeps_total(env):
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 50000), part("D2", 30000), part("D3", 20000)])
    assert executed_total(env) == 100000 and len(env.payments) == 3
    assert {executed_total(env, d) for d in ("D1", "D2", "D3")} == {50000, 30000, 20000}


def test_partial_allocation_leaves_rest_unexecuted(env):
    env.add_payment("1", 100000)
    res = alloc(env, "1", [part("D1", 60000)])
    rest = [p for p in env.payments.values() if p["attributes"]["status"] == "not_executed"]
    assert res["rest"] == 40000 and len(rest) == 1 and rest[0]["attributes"]["amount"] == 40000 and rest[0]["rel"]["deal"] is None
    assert executed_total(env) == 60000


@pytest.mark.parametrize("parts,msg", [
    ([part("D1", 60000), part("D2", 50000)], "больше суммы платежа"),
    ([part("D1", 1000), part("D1", 2000)], "дважды"),
    ([], "Не выбрана"),
    ([part("D1", 0)], "Не выбрана"),
    ([part("D1", -5)], "Не выбрана"),
])
def test_bad_parts_are_rejected_without_side_effects(env, parts, msg):
    env.add_payment("1", 100000)
    with pytest.raises(pu._UserError, match=msg):
        alloc(env, "1", parts)
    assert len(env.payments) == 1 and env.payments["1"]["rel"]["deal"] is None and env.payments["1"]["attributes"]["status"] == "not_executed"


def test_cannot_allocate_twice_or_outgoing(env):
    env.add_payment("1", 1000, deal="D1", status="executed")
    with pytest.raises(pu._UserError, match="уже привязан"):
        alloc(env, "1", [part("D2", 1000)])
    env.add_payment("2", 1000, direction="outcome")
    with pytest.raises(pu._UserError, match="входящие"):
        alloc(env, "2", [part("D2", 1000)])


def test_kopecks_and_exact_sum(env):
    env.add_payment("1", 100000.10)
    alloc(env, "1", [part("D1", 33333.33), part("D2", 33333.33), part("D3", 33333.44)])
    assert executed_total(env) == 100000.10


def test_invoice_without_deal_gets_deal_and_payment_is_linked(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1")
    alloc(env, "1", [part("D1", 100000, invoice="I1")])
    assert env.invoices["I1"]["deal"] == "D1" and env.payments["1"]["rel"]["invoice"] == "I1" and env.payments["1"]["rel"]["deal"] == "D1"


def test_split_with_invoices_on_both_parts(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1"); env.add_invoice("I2")
    alloc(env, "1", [part("D1", 70000, invoice="I1"), part("D2", 30000, invoice="I2")])
    linked = {(p["rel"]["deal"], p["rel"]["invoice"]) for p in env.payments.values()}
    assert linked == {("D1", "I1"), ("D2", "I2")} and executed_total(env) == 100000


def test_same_invoice_in_two_parts_is_refused(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1")
    with pytest.raises(pu._UserError, match="уже привязан к другой сделке"):
        alloc(env, "1", [part("D1", 50000, invoice="I1"), part("D2", 50000, invoice="I1")])
    assert env.invoices["I1"]["deal"] is None and len(env.payments) == 1 and env.payments["1"]["rel"]["deal"] is None


def test_invoice_of_other_deal_is_refused_and_untouched(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1", deal="D2")
    with pytest.raises(pu._UserError, match="другой сделке"):
        alloc(env, "1", [part("D1", 100000, invoice="I1")])
    assert env.invoices["I1"]["deal"] == "D2" and len(env.payments) == 1


def test_invoice_of_same_deal_is_fine(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1", deal="D1")
    alloc(env, "1", [part("D1", 100000, invoice="I1")])
    assert env.payments["1"]["rel"]["invoice"] == "I1"


# ───────────── сбои посередине: всё откатывается ─────────────

def test_failure_on_second_part_rolls_everything_back(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1")
    calls = {"n": 0}

    def fail(op, path, body):
        if op == "POST":
            calls["n"] += 1
            if calls["n"] == 2:
                raise status_error(400)
    env.fail = fail
    with pytest.raises(Exception):
        alloc(env, "1", [part("D1", 40000, invoice="I1"), part("D2", 30000), part("D3", 30000)])
    assert len(env.payments) == 1 and env.payments["1"]["rel"]["deal"] is None and env.payments["1"]["attributes"]["amount"] == 100000
    assert env.invoices["I1"]["deal"] is None
    assert env.payments["1"]["attributes"]["status"] == "not_executed"


def test_failure_on_final_patch_of_original_rolls_back(env):
    env.add_payment("1", 100000)

    def fail(op, path, body):
        if op == "PATCH" and path == "invoice-payments/1" and (body["data"].get("relationships") or {}).get("deal", {}).get("data"):
            raise status_error(500)
    env.fail = fail
    with pytest.raises(Exception):
        alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    assert list(env.payments) == ["1"] and env.payments["1"]["attributes"]["amount"] == 100000 and env.payments["1"]["rel"]["deal"] is None


def test_ambiguous_create_is_found_by_marker_not_duplicated(env):
    """Synergy создала часть, но ответила 500: повторно не создаём, находим по метке разноски."""
    env.add_payment("1", 100000)
    real = env.post_once

    def create_then_500(path, payload):
        real(path, payload)
        raise status_error(500)
    env.post_once = create_then_500
    alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    assert len(env.payments) == 2 and executed_total(env) == 100000


def test_double_click_does_not_double_allocate(env):
    """Два одновременных запроса на один платёж (двойное нажатие, два бухгалтера): деньги не удваиваются."""
    env.add_payment("1", 100000)
    results: list = []

    def run():
        try:
            results.append(("ok", alloc(env, "1", [part("D1", 60000), part("D2", 40000)])))
        except Exception as e:   # noqa: BLE001
            results.append(("err", e))
    barrier = threading.Barrier(2)
    orig_full = pu._full_payment

    def synced_full(cl, pid):
        out = orig_full(cl, pid)
        try:
            barrier.wait(timeout=2)   # оба потока успели прочитать «платёж ещё не разнесён»
        except threading.BrokenBarrierError:
            pass
        return out
    pu._full_payment = synced_full
    try:
        ts = [threading.Thread(target=run) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        pu._full_payment = orig_full
    assert sum(1 for k, _ in results if k == "ok") == 1, results
    assert executed_total(env) == 100000 and len(env.payments) == 2


# ───────────── пересчёт суммы сделки ─────────────

def test_recount_counts_only_executed_income(env):
    env.add_payment("1", 1000, status="executed", deal="D1")
    env.add_payment("2", 500, status="not_executed", deal="D1")
    env.add_payment("3", 700, status="executed", deal="D1", direction="outcome")
    assert pu._recount_deal(env, "D1") == 1000


def test_recount_beyond_first_page(env):
    for i in range(1, 61):
        env.add_payment(str(i), 1000, status="executed", deal="D1", number=i)
    assert pu._recount_deal(env, "D1") == 60000, "сумма платежей сделки считает только первые 50 платежей"


def test_recount_refuses_to_write_underestimated_sum(env):
    """Список обрезан и докачать нельзя: заниженную сумму в сделку не пишем, старая цифра остаётся."""
    for i in range(1, 61):
        env.add_payment(str(i), 1000, status="executed", deal="D1", number=i)
    env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] = 60000
    real = env.get
    env.get = lambda path, **kw: {**real(path), "data": real(path)["data"][:50]} if "invoice-payments" in path and path.startswith("deals") else real(path, **kw)
    with pytest.raises(RuntimeError, match="сумму не пишу"):
        pu._recount_deal(env, "D1")
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 60000


# ───────────── отмена ─────────────

def test_undo_single(env):
    env.add_payment("1", 100000, description="из 1С")
    alloc(env, "1", [part("D1", 100000)])
    pu._undo(env.settings, "1", {"user": "Б"})
    p = env.payments["1"]
    assert p["rel"]["deal"] is None and p["attributes"]["status"] == "not_executed" and p["attributes"]["amount"] == 100000
    assert p["attributes"]["description"] == "из 1С"
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 0


def test_undo_split_restores_original_and_removes_parts(env):
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 50000), part("D2", 30000)])      # + остаток 20000
    assert len(env.payments) == 3
    pu._undo(env.settings, "1", {})
    assert list(env.payments) == ["1"] and env.payments["1"]["attributes"]["amount"] == 100000 and executed_total(env) == 0


def test_undo_with_invoice_unsets_deal_we_set(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1")
    alloc(env, "1", [part("D1", 100000, invoice="I1")])
    pu._undo(env.settings, "1", {})
    assert env.invoices["I1"]["deal"] is None and env.payments["1"]["rel"]["invoice"] is None


def test_undo_keeps_deal_of_invoice_that_was_already_linked(env):
    env.add_payment("1", 100000)
    env.add_invoice("I1", deal="D1")
    alloc(env, "1", [part("D1", 100000, invoice="I1")])
    pu._undo(env.settings, "1", {})
    assert env.invoices["I1"]["deal"] == "D1"


def test_undo_twice_is_refused(env):
    env.add_payment("1", 1000)
    alloc(env, "1", [part("D1", 1000)])
    pu._undo(env.settings, "1", {})
    with pytest.raises(pu._UserError):
        pu._undo(env.settings, "1", {})


def test_reallocate_after_undo(env):
    env.add_payment("1", 1000)
    alloc(env, "1", [part("D1", 1000)])
    pu._undo(env.settings, "1", {})
    alloc(env, "1", [part("D2", 600), part("D3", 400)])
    assert executed_total(env) == 1000 and env.payments["1"]["rel"]["deal"] == "D2"


def test_undo_refused_if_part_was_edited_by_hand(env):
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    new = next(i for i in env.payments if i != "1")
    env.payments[new]["attributes"]["amount"] = 39000      # бухгалтер поправил вручную
    with pytest.raises(pu._UserError, match="изменена вручную"):
        pu._undo(env.settings, "1", {})
    assert env.payments["1"]["attributes"]["amount"] == 60000 and env.payments["1"]["rel"]["deal"] == "D1"


def test_undo_aborts_if_part_cannot_be_deleted(env):
    """Часть не удалилась — исходный платёж восстанавливать нельзя: получится двойной учёт денег."""
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    real_delete = env.delete
    env.delete = lambda path: 500
    with pytest.raises(Exception):
        pu._undo(env.settings, "1", {})
    env.delete = real_delete
    assert env.payments["1"]["attributes"]["amount"] == 60000 and env.payments["1"]["rel"]["deal"] == "D1", "исходный платёж не должен меняться"
    pu._undo(env.settings, "1", {})     # после сбоя отмену можно повторить
    assert list(env.payments) == ["1"] and env.payments["1"]["attributes"]["amount"] == 100000


def test_undo_part_deleted_by_hand_is_tolerated(env):
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    new = next(i for i in env.payments if i != "1")
    env.payments.pop(new)
    pu._undo(env.settings, "1", {})
    assert env.payments["1"]["attributes"]["amount"] == 100000


# ───────────── фоновое соединение не должно «залипать» (26.11: 4 000 ошибок «database is locked») ─────────────

def test_background_connection_can_write_after_foreign_commit(tmp_path):
    import sqlite3
    path = str(tmp_path / "wal.db")
    a = sqlite3.connect(path, timeout=0.3); a.execute("PRAGMA journal_mode=WAL")
    a.execute("CREATE TABLE pay_meta (k TEXT PRIMARY KEY, v TEXT)"); a.commit()
    b = sqlite3.connect(path, timeout=0.3)
    assert pu._one(a, "SELECT v FROM pay_meta WHERE k='x'") is None
    b.execute("INSERT INTO pay_meta VALUES ('x','1')"); b.commit()               # соседний процесс записал
    a.execute("INSERT OR REPLACE INTO pay_meta VALUES ('y','2')"); a.commit()    # у нас запись обязана пройти


def test_no_unclosed_fetchone_left_in_payments_module():
    import re
    from pathlib import Path
    src = (Path(pu.__file__)).read_text(encoding="utf-8")
    bad = [i + 1 for i, line in enumerate(src.splitlines()) if re.search(r"conn\.execute\(.*\)\.fetchone\(\)", line)]
    assert not bad, f"fetchone() без закрытия курсора в строках {bad}: используйте _one(conn, ...)"


# ───────────── фоновый «хвост» разноса (30.11.2026: помощник не должен ждать пересчёта) ─────────────

@pytest.fixture()
def async_env(env, monkeypatch):
    started = []

    class Stub:                       # поток не запускаем: хвост запустит сам тест, так результат детерминирован
        def __init__(self, target=None, args=(), **kw):
            started.append((target, args))

        def start(self):
            pass
    monkeypatch.setattr(pu.threading, "Thread", Stub)
    env.settings.pay_post_async = True
    env.started = started
    return env


def test_async_allocation_answers_before_recount_and_tail_finishes_it(async_env):
    env = async_env
    env.add_payment("1", 100000)
    res = alloc(env, "1", [part("D1", 100000)])
    assert res["async"] and res["paid"] == {}
    # главное сделано сразу: платёж проведён и привязан
    assert env.payments["1"]["rel"]["deal"] == "D1" and env.payments["1"]["attributes"]["status"] == "executed"
    # а пересчёт суммы сделки ещё не выполнен: он в очереди
    assert pu.FIELD_PAID not in env.deals["D1"]["attributes"]["customs"]
    conn = pu._db(env.settings)
    rows = conn.execute("SELECT id, done, payload FROM pay_post").fetchall()
    assert len(rows) == 1 and rows[0]["done"] == 0 and "D1" in rows[0]["payload"]
    pu._run_post(env.settings, rows[0]["id"])
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 100000
    assert pu._db(env.settings).execute("SELECT done FROM pay_post").fetchone()["done"] == 1


def test_tail_is_not_run_twice_and_unfinished_tail_is_resumed(async_env):
    env = async_env
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 100000)])
    rid = pu._db(env.settings).execute("SELECT id FROM pay_post").fetchone()["id"]
    pu._run_post(env.settings, rid)
    n_before = len(env.log)
    pu._run_post(env.settings, rid)                      # уже выполнен — второй раз ничего не делаем
    assert len(env.log) == n_before
    conn = pu._db(env.settings)                          # «сервис перезапустили посреди хвоста»: строка осталась недоделанной
    conn.execute("UPDATE pay_post SET done=0, created='2000-01-01T00:00:00'")
    conn.commit()
    env.started.clear()
    pu.resume_post(env.settings)
    assert env.started and env.started[0][1] == (env.settings, rid)


def test_tail_failure_is_remembered_not_lost(async_env):
    env = async_env
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 100000)])
    rid = pu._db(env.settings).execute("SELECT id FROM pay_post").fetchone()["id"]
    env.fail = lambda op, path, body: (_ for _ in ()).throw(status_error(500)) if op == "PATCH" and path.startswith("deals/") else None
    pu._run_post(env.settings, rid)
    row = pu._db(env.settings).execute("SELECT done, error FROM pay_post").fetchone()
    assert row["done"] == 1 and "сумма сделки D1" in (row["error"] or "")      # платёж не пострадал, ошибку видно, таймер досчитает
    assert env.payments["1"]["rel"]["deal"] == "D1"


def test_async_undo_restores_payment_at_once_and_recounts_in_tail(async_env):
    env = async_env
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    for r in pu._db(env.settings).execute("SELECT id FROM pay_post").fetchall():
        pu._run_post(env.settings, r["id"])
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 60000
    res = pu._undo(env.settings, "1", {"user": "Бухгалтер"})
    assert res["ok"] and res["async"]
    assert env.payments["1"]["attributes"]["status"] == "not_executed" and env.payments["1"]["rel"]["deal"] is None and len(env.payments) == 1
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 60000          # пересчёт ещё в очереди
    for r in pu._db(env.settings).execute("SELECT id FROM pay_post WHERE done=0").fetchall():
        pu._run_post(env.settings, r["id"])
    assert env.deals["D1"]["attributes"]["customs"][pu.FIELD_PAID] == 0 and env.deals["D2"]["attributes"]["customs"][pu.FIELD_PAID] == 0


# ───────────── проверки сервера перед разноской (09.12.2026) ─────────────

def _views(env, **kw):
    base = {"number": 101, "total": 10000.0, "left": 10000.0, "stage": "Работаем", "client_id": "", "client": ""}
    return lambda cl, conn, ids, **k: {i: {**base, "id": i, **kw} for i in ids}


def test_overpay_needs_confirmation_and_then_goes_through(env, monkeypatch):
    env.add_payment("1", 100000)
    monkeypatch.setattr(pu, "deal_info", _views(env))
    with pytest.raises(pu._NeedConfirm, match="больше остатка"):
        alloc(env, "1", [part("D1", 100000)])
    assert env.payments["1"]["rel"]["deal"] is None, "до подтверждения ничего не записано"
    pu._allocate(env.settings, "1", {"user": "Б", "parts": [part("D1", 100000)], "confirmed": True})
    assert env.payments["1"]["rel"]["deal"] == "D1"


def test_payment_within_deal_balance_needs_no_confirmation(env, monkeypatch):
    env.add_payment("1", 10000)
    monkeypatch.setattr(pu, "deal_info", _views(env))
    alloc(env, "1", [part("D1", 10000)])
    assert env.payments["1"]["rel"]["deal"] == "D1"


def test_other_company_is_flagged(env, monkeypatch):
    env.add_payment("1", 5000)
    env.companies["C1"] = {"inn": "7800000001"}
    _db = pu._db(env.settings); _db.execute("INSERT INTO pay_cache (id, payer_inn) VALUES ('1', '7811111111')"); _db.commit()
    monkeypatch.setattr(pu, "deal_info", _views(env, client_id="C1", client="Чужая"))
    with pytest.raises(pu._NeedConfirm, match="другая компания"):
        alloc(env, "1", [part("D1", 5000)])


def test_same_company_inn_is_not_flagged(env, monkeypatch):
    env.add_payment("1", 5000)
    env.companies["C1"] = {"inn": "7811111111"}
    _db = pu._db(env.settings); _db.execute("INSERT INTO pay_cache (id, payer_inn) VALUES ('1', '7811111111')"); _db.commit()
    monkeypatch.setattr(pu, "deal_info", _views(env, client_id="C1"))
    alloc(env, "1", [part("D1", 5000)])


def test_closed_deal_stage_is_flagged(env, monkeypatch):
    env.add_payment("1", 5000)
    monkeypatch.setattr(pu, "deal_info", _views(env, stage="Период закрыт"))
    with pytest.raises(pu._NeedConfirm, match="Период закрыт"):
        alloc(env, "1", [part("D1", 5000)])


def test_paid_invoice_is_flagged(env, monkeypatch):
    env.add_payment("1", 5000)
    env.add_invoice("I1", deal="D1")
    env.invoices["I1"]["attributes"]["status"] = "paid"
    monkeypatch.setattr(pu, "deal_info", _views(env))
    with pytest.raises(pu._NeedConfirm, match="уже оплачен"):
        alloc(env, "1", [part("D1", 5000, invoice="I1")])


def test_undo_refused_if_original_was_edited_by_hand(env):
    env.add_payment("1", 100000)
    alloc(env, "1", [part("D1", 60000), part("D2", 40000)])
    env.payments["1"]["attributes"]["amount"] = 55000
    with pytest.raises(pu._UserError, match="Исходный платёж уже изменён"):
        pu._undo(env.settings, "1", {})
    assert len([p for p in env.payments.values() if p["attributes"]["status"] == "executed"]) == 2, "части не удалены"


# ───────────── привязка счёта к сделке: предупреждения (09.12.2026) ─────────────

def _inv_env(env):
    import sqlite3
    db = pu._db(env.settings)
    db.execute("CREATE TABLE IF NOT EXISTS invoice_requests (id INTEGER PRIMARY KEY, deal_id TEXT, created_at TEXT, status TEXT, kind TEXT, total TEXT)")
    db.execute("INSERT INTO invoice_requests VALUES (47, 'D1', '2026-12-09T09:37:02', 'sent', 'invoice', '48000.0')")
    db.execute("INSERT OR REPLACE INTO inv_cache (id, number, amount, payer_inn) VALUES ('I1', 'БСБП-000423', 52000, '290219349564')")
    db.commit()
    env.add_invoice("I1")
    return db


def test_invoice_bind_warns_if_amount_differs_from_request(env):
    _inv_env(env)
    with pytest.raises(pu._NeedConfirm, match="сумма 48 000"):
        pu._inv_set_deal(env.settings, "I1", {"deal_id": "D1", "user": "А"})
    assert env.invoices["I1"]["deal"] is None, "до подтверждения ничего не записано"


def test_invoice_bind_confirmed_goes_through(env, monkeypatch):
    _inv_env(env)
    monkeypatch.setattr("app.invoice_auto.on_bound", lambda *a, **k: None)
    pu._inv_set_deal(env.settings, "I1", {"deal_id": "D1", "user": "А", "confirmed": True})
    assert env.invoices["I1"]["deal"] == "D1"


def test_invoice_bind_without_request_has_no_warning(env, monkeypatch):
    db = _inv_env(env)
    db.execute("DELETE FROM invoice_requests"); db.commit()
    monkeypatch.setattr("app.invoice_auto.on_bound", lambda *a, **k: None)
    pu._inv_set_deal(env.settings, "I1", {"deal_id": "D1", "user": "А"})
    assert env.invoices["I1"]["deal"] == "D1"


# ───────────── поле «сумма счета» (custom-30816), 09.12.2026 ─────────────

def test_request_writes_invoice_sum_into_deal(env):
    from app import invoice_request as ir
    assert ir.write_invoice_sum(env, "D1", 48000.0) is True
    assert env.deals["D1"]["attributes"]["customs"]["custom-30816"] == 48000.0
    assert ir.write_invoice_sum(env, "D1", None) is False


def test_write_invoice_sum_failure_does_not_raise(env):
    from app import invoice_request as ir

    class Broken:
        def patch(self, *a, **k):
            raise RuntimeError("422")
    assert ir.write_invoice_sum(Broken(), "D1", 1000) is False


def test_deal_view_shows_invoice_sum_and_matches_by_it():
    x = {"id": "9", "attributes": {"number": 66997, "name": "x", "customs": {"custom-30816": 52000}}, "relationships": {}}
    v = pu._deal_view(x, {}, {52000.0})
    assert v["inv_sum"] == 52000.0 and v["sum_match"] is True
