"""Контроль «Остаток руб З» → статус сделки (алгоритм владельца 09.12.2026): Оплачено + остаток<0 → ДОЛГ, ДОЛГ + остаток≥0 → Оплачено."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("debt_status", Path(__file__).resolve().parents[1] / "scripts" / "debt_status.py")
ds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ds)

DEBT, PAID, INV, NONE = "4173", "4130", "4172", "67"


def deal(status, bal, total=26000.0, paid=0.0, name="738276"):
    cu = {"custom-12012": bal, "custom-11983": total, "custom-30778": paid}
    return {"id": "1", "attributes": {"customs": cu, "name": name}, "relationships": {"status": {"data": {"type": "deal-statuses", "id": status}}}}


def test_paid_but_negative_becomes_debt():
    assert ds.decide(deal(PAID, "-5000.0", paid=21000.0)) == DEBT


def test_invoice_issued_waiting_for_payment_is_not_debt():
    assert ds.decide(deal(INV, "-26000.0")) is None, "счёт выставлен, платежа ещё нет — это ожидание оплаты, не долг"


def test_no_status_is_not_touched():
    assert ds.decide(deal(NONE, "-26000.0")) is None


def test_debt_paid_off_becomes_paid():
    assert ds.decide(deal(DEBT, "0.0", paid=26000.0)) == PAID
    assert ds.decide(deal(DEBT, "1000.0", paid=27000.0)) == PAID


def test_empty_paid_field_never_means_paid():
    assert ds.decide(deal(DEBT, "26000.0", paid=None)) is None, "пустая «Сумма платежей» даёт +Сумма З (дефект формулы CRM)"


def test_still_negative_debt_stays():
    assert ds.decide(deal(DEBT, "-100.0", paid=25900.0)) is None


def test_archive_1c_deals_untouched():
    assert ds.decide(deal(PAID, "-5000.0", name="1С МСК стр. 12")) is None


def test_no_balance_no_action():
    assert ds.decide(deal(PAID, None)) is None


def test_webhook_check_is_debounced_and_runs_once(monkeypatch):
    import time
    from app import debt_status as m
    calls = []
    monkeypatch.setattr(m, "check_deal", lambda cl, did: calls.append(did) or None)
    monkeypatch.setattr(m, "_client", lambda: object())
    m.schedule("3644420", delay=0.3)
    time.sleep(0.15)
    m.schedule("3644420", delay=0.3)      # новая правка сдвинула срок
    m.schedule("не-число", delay=0.0)     # мусор в теле вебхука игнорируем
    time.sleep(0.25)
    assert calls == [], "через 0,4 с после первой правки, но 0,25 с после второй — рано"
    for _ in range(40):                   # рабочий поток просыпается раз в секунду
        if calls:
            break
        time.sleep(0.1)
    time.sleep(1.2)
    assert calls == ["3644420"], "после тишины проверка выполнена один раз"
