import sqlite3

from app import payment_auto as pa


def test_parse_invoice_ref():
    assert pa.parse_invoice_ref("Оплата по Счет на оплату № 3070 от 07 декабря 2026. В том числе НДС 22") == (3070, "2026-12-07")
    assert pa.parse_invoice_ref("Оплата по счёту № 12 от 5 января 2027 г.") == (12, "2027-01-05")
    assert pa.parse_invoice_ref("Оплата за технику") is None


class _Cl:
    def __init__(self, deals):
        self.deals = deals

    def get(self, path, **kw):
        return {"data": {"attributes": {"number": self.deals[path.split("/")[1]][0], "customs": self.deals[path.split("/")[1]][1]}}}


def _db(freight=True):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""CREATE TABLE inv_cache (id, number, issued, amount, balance, status, payer_inn, deal_id, deal_number);
      CREATE TABLE freight_deals (parent_deal_id, trip_no, child_deal_id, child_number, status, error, at);
      CREATE TABLE invoice_requests (id INTEGER PRIMARY KEY, deal_id, status, text);""")
    c.execute("INSERT INTO inv_cache VALUES ('68660','CКБП-003070','2026-12-07',66000,66000,'not_paid','7814687120','10','66988')")
    c.execute("INSERT INTO invoice_requests (deal_id,status,text) VALUES ('10','sent','Сумма за услугу: 30 000 ₽')")
    if freight:   # старый набор (#38) и последний (#40): берём последний
        for pid, trip, cid, num, at in (("10#38", 1, "21", "66990", "2026-12-07T07:57"), ("10#38", 2, "22", "66991", "2026-12-07T07:57"),
                                        ("10#40", 1, "23", "66992", "2026-12-07T08:05"), ("10#40", 2, "24", "66993", "2026-12-07T08:05")):
            c.execute("INSERT INTO freight_deals VALUES (?,?,?,?,'created',NULL,?)", (pid, trip, cid, num, at))
    return c


PAY = {"id": "1", "direction": "income", "deal_id": None, "amount": 66000.0, "payer_inn": "7814687120",
       "purpose": "Оплата по Счет на оплату № 3070 от 07 декабря 2026. НДС", "number": "635", "op_at": "2026-12-07", "payer_name": "X"}
DEALS = {"10": ("66988", {}), "23": ("66992", {"custom-83": 18000.0, "custom-27801": 0.0}), "24": ("66993", {"custom-83": 18000.0, "custom-27801": 0.0}),
         "21": ("66990", {"custom-83": 18000.0}), "22": ("66991", {"custom-83": 18000.0})}


def test_full_chain_uses_last_freight_set():
    r = pa.plan(_db(), _Cl(DEALS), PAY)
    assert r["ok"], r
    assert [(p["number"], p["amount"]) for p in r["parts"]] == [("66988", 30000.0), ("66992", 18000.0), ("66993", 18000.0)]
    assert r["parts"][0]["invoice_id"] == "68660" and "invoice_id" not in r["parts"][1]


def test_partial_payment_is_left_to_people():
    r = pa.plan(_db(), _Cl(DEALS), {**PAY, "amount": 30000.0})
    assert not r["ok"] and "не равна" in r["why"]


def test_sums_must_match_invoice():
    r = pa.plan(_db(freight=False), _Cl(DEALS), PAY)
    assert not r["ok"] and "не сошлись" in r["why"]


def test_deal_with_payments_is_left_to_people():
    deals = {**DEALS, "23": ("66992", {"custom-83": 18000.0, "custom-30778": 5000.0})}
    r = pa.plan(_db(), _Cl(deals), PAY)
    assert not r["ok"] and "уже есть платежи" in r["why"]
