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


UPD = """Универсальный передаточный документ
Счет-фактура № 651 от 21 ноября 2026 г.            (1)
Продавец: ООО "СК ТЕХНОРЕСУРС"                      (2)
ИНН/КПП продавца: 7811634064/780401001              (2б)
Покупатель: АО "МЕТАЛЛУРГИЧЕСКИЙ ЗАВОД "ПЕТРОСТАЛЬ"   (6)
ИНН/КПП покупателя: 7805059786/780501001            (6б)
Всего к оплате (9)                       22 000,00      3 666,67      22 000,00
"""
DEAL_U = {"id": "3643745", "number": "66894", "inns": {"7805059786"}, "client": "Петросталь", "expected_total": 22000.0}


def test_upd_parse_and_verify_ok():
    from app.invoice_check import parse_upd_text, verify_upd
    p = parse_upd_text(UPD)
    assert (p["number"], p["date"], p["buyer_inn"], p["total"]) == ("651", "2026-11-21", "7805059786", 22000.0)
    assert verify_upd(p, DEAL_U) == (True, [], [])


def test_upd_wrong_customer_and_unreadable():
    from app.invoice_check import parse_upd_text, verify_upd
    ok, bad, _ = verify_upd(parse_upd_text(UPD), dict(DEAL_U, inns={"7804548657"}))
    assert not ok and "покупатель в УПД" in bad[0]
    ok, bad, _ = verify_upd(parse_upd_text(""), DEAL_U)
    assert not ok and any("номер и дату" in b for b in bad)


def test_upd_sum_mismatch_is_warning_only():
    from app.invoice_check import parse_upd_text, verify_upd
    ok, bad, warn = verify_upd(parse_upd_text(UPD), dict(DEAL_U, expected_total=30000.0))
    assert ok and warn
