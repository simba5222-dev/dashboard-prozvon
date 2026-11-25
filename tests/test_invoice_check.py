from app.invoice_check import find_invoice, parse_invoice_text, verify

TEXT = """Счет на оплату № 2989 от 25 ноября 2026 г.

Поставщик      ООО "СК ТЕХНОРЕСУРС", ИНН 7811634064, КПП 780401001, 195197,
(Исполнитель): Санкт-Петербург

Покупатель        ООО "ТЕХНОСТРОЙ", ИНН 7804548657, КПП 781401001, 197349, Город
(Заказчик):       Санкт-Петербург

                                          Итого:       70 000,00
                                 Всего к оплате:       70 000,00
"""
CRM = [("68604", "CКБП-002989", "2026-11-25", "7804548657", None, 70000.0)]
DEAL = {"id": "3643745", "number": "66894", "inns": {"7805059786"}, "client": "АО Петросталь", "expected_total": 22000.0}


def test_parse():
    p = parse_invoice_text(TEXT)
    assert (p["number"], p["date"], p["buyer_inn"], p["total"]) == ("2989", "2026-11-25", "7804548657", 70000.0)
    assert p["buyer_name"] == 'ООО "ТЕХНОСТРОЙ"'


def test_wrong_customer_is_rejected():
    p = parse_invoice_text(TEXT)
    ok, bad, warn = verify(p, find_invoice(CRM, p["number"], p["date"]), DEAL)
    assert not ok and "ТЕХНОСТРОЙ" in bad[0] and warn


def test_right_customer_passes_with_amount_warning_only():
    p = parse_invoice_text(TEXT)
    deal = dict(DEAL, inns={"7804548657"}, id="1", expected_total=None)
    assert verify(p, find_invoice(CRM, "2989", "2026-11-25"), deal) == (True, [], [])


def test_invoice_on_other_deal_and_missing_invoice():
    p = parse_invoice_text(TEXT)
    deal = dict(DEAL, inns={"7804548657"}, expected_total=None)
    taken = [("68604", "СКБП-002989", "2026-11-25", "7804548657", "999", 70000.0)]
    assert not verify(p, find_invoice(taken, "2989", "2026-11-25"), deal)[0]
    assert "нет в CRM" in verify(p, None, deal)[1][0]


def test_unreadable_scan():
    ok, bad, _ = verify(parse_invoice_text(""), None, DEAL)
    assert not ok and any("номер" in b for b in bad)
