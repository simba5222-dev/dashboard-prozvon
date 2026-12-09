"""Контроль «Остаток руб З» → статус сделки: остаток < 0 → «ДОЛГ !!!» при любом статусе (даже без оплаты, 10.12.2026); ДОЛГ + остаток ≥ 0 → «Оплачено»."""
from app import debt_status as ds

DEBT, PAID, INV, NONE = "4173", "4130", "4172", "67"


def deal(status, bal, total=26000.0, paid=0.0, name="738276"):
    cu = {"custom-12012": bal, "custom-11983": total, "custom-30778": paid}
    return {"id": "1", "attributes": {"customs": cu, "name": name}, "relationships": {"status": {"data": {"type": "deal-statuses", "id": status}}}}


def test_paid_but_negative_becomes_debt():
    assert ds.decide(deal(PAID, "-5000.0", paid=21000.0)) == DEBT


def test_debt_is_set_even_without_any_payment():
    assert ds.decide(deal(INV, "-26000.0")) == DEBT, "наработка пошла, оплаты не было — долг (уточнение владельца 10.12.2026)"
    assert ds.decide(deal(NONE, "-26000.0")) == DEBT


def test_zero_remainder_means_no_debt_yet():
    assert ds.decide(deal(INV, "0.0", total=0.0)) is None, "новая сделка: наработки нет, «Счет выставлен» остаётся"


def test_already_debt_not_rewritten():
    assert ds.decide(deal(DEBT, "-26000.0")) is None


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


class _Cl:
    def __init__(self, payments):
        self.payments, self.patches = payments, []

    def get(self, path, **kw):
        if path.endswith("/invoice-payments"):
            return {"data": self.payments}
        return {"data": deal(NONE, "-26000.0", paid=0.0)}   # после записи нуля CRM пересчитала остаток

    def patch(self, path, body):
        self.patches.append((path, body))


def test_prepare_writes_zero_for_deal_without_payments(monkeypatch):
    monkeypatch.setattr(ds.time, "sleep", lambda s: None)
    monkeypatch.setattr(ds, "log", lambda r: None)
    cl = _Cl([])
    out = ds.prepare(cl, deal(NONE, "26000.0", paid=None))
    assert cl.patches and cl.patches[0][1]["data"]["attributes"]["customs"] == {"custom-30778": 0}
    assert ds.decide(out) == DEBT


def test_prepare_does_not_zero_deal_with_payments(monkeypatch):
    cl = _Cl([{"id": "1"}])
    d = deal(NONE, "26000.0", paid=None)
    assert ds.prepare(cl, d) is d and cl.patches == []


def test_prepare_skips_archive_and_deals_without_sum(monkeypatch):
    cl = _Cl([])
    ds.prepare(cl, deal(NONE, "26000.0", paid=None, name="1С МСК стр. 3"))
    ds.prepare(cl, deal(NONE, "0.0", total=0.0, paid=None))
    assert cl.patches == []
