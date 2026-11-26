"""Счета и УПД: все варианты, которые видел или может принести помощник (проверка 26.11.2026).

Фрагменты `SUPPLIER_*` — с настоящего комплекта «рапорт, счёт 651, УПД 645» от 21.11 (документы поставщика ООО «РПК» на
нашу компанию, скан, распознан tesseract). Это не наш документ клиенту, и система обязана его не принять."""
from pathlib import Path

import pytest

from app.invoice_check import (OUR_INN, find_invoice, parse_invoice_text, parse_upd_text, verify, verify_upd)

SUPPLIER_INVOICE = (Path(__file__).parent / "fixtures_supplier_invoice_ocr.txt").read_text(encoding="utf-8")
SUPPLIER_UPD = """Документ об отгрузке Универсальный передаточный документ, № 645 от 21.11.2026 (5а)
Продавец: ООО "РПК" (2) Покупатель: ООО "СК ТЕХНОРЕСУРС" (6)
ИНН/КПП продавца: 4703183323/780701001 (26) ИНН/КПП покупателя: 7811634064/780401001 (66)
Всего к оплате (9)    12 295,09   X   2 704,91   15 000,00
"""
CLIENT_DEAL = {"id": "10", "number": "66894", "inns": {"7804548657"}, "client": "ООО ТЕХНОСТРОЙ", "expected_total": None}


def inv_text(number="2989", date="25 ноября 2026 г.", buyer='ООО "ТЕХНОСТРОЙ", ИНН 7804548657, КПП 781401001', gap="        "):
    return (f"Счет на оплату № {number} от {date}\n\nПоставщик      ООО \"СК ТЕХНОРЕСУРС\", ИНН 7811634064, КПП 780401001\n"
            f"Покупатель{gap}{buyer}, 197349, Санкт-Петербург\n\n   Итого:       70 000,00\n   Всего к оплате:       70 000,00\n")


# ───────────── настоящий документ поставщика ─────────────

def test_real_supplier_invoice_is_parsed_and_refused_with_clear_reason():
    p = parse_invoice_text(SUPPLIER_INVOICE)
    assert (p["number"], p["date"], p["buyer_inn"], p["total"]) == ("651", "2026-11-21", OUR_INN, 15000.0)
    ok, bad, _ = verify(p, ("1", "СКБП-000651", "2026-11-21", OUR_INN, None, 15000.0), CLIENT_DEAL)
    assert not ok and any("ПОСТАВЩИКА" in b for b in bad)


def test_real_supplier_upd_is_parsed_and_refused_with_clear_reason():
    p = parse_upd_text(SUPPLIER_UPD)
    assert (p["number"], p["date"], p["buyer_inn"]) == ("645", "2026-11-21", OUR_INN)
    assert p["total"] == 15000.0, "берём последнее число строки (с налогом), а не стоимость без налога"
    ok, bad, _ = verify_upd(p, CLIENT_DEAL)
    assert not ok and any("ПОСТАВЩИКА" in b for b in bad)


# ───────────── разбор счёта: варианты оформления ─────────────

@pytest.mark.parametrize("kw,number,date", [
    ({}, "2989", "2026-11-25"),
    ({"number": "СКБП-002989"}, "СКБП-002989", "2026-11-25"),
    ({"date": "5 декабря 2026"}, "2989", "2026-12-05"),
    ({"date": "5 ДЕКАБРЯ 2026 г."}, "2989", "2026-12-05"),
    ({"date": "05.12.2026"}, "2989", "2026-12-05"),
    ({"gap": " "}, "2989", "2026-11-25"),                       # одиночный пробел (после распознавания)
    ({"gap": " (Заказчик): "}, "2989", "2026-11-25"),
    ({"buyer": 'ИП Петров Пётр, ИНН 780412345678'}, "2989", "2026-11-25"),     # ИНН ИП: 12 цифр
])
def test_invoice_variants_parse(kw, number, date):
    p = parse_invoice_text(inv_text(**kw))
    assert p["number"] == number and p["date"] == date and p["buyer_inn"] and p["total"] == 70000.0


def test_invoice_buyer_name_with_comma():
    p = parse_invoice_text(inv_text(buyer='ООО "Ромашка, Лютик", ИНН 7804548657, КПП 1'))
    assert p["buyer_inn"] == "7804548657" and "Ромашка" in p["buyer_name"]


@pytest.mark.parametrize("text", ["", "   ", "\x0c", "случайный текст без счёта", "Счет на оплату № от"])
def test_unreadable_documents_are_refused_not_crash(text):
    p = parse_invoice_text(text)
    ok, bad, _ = verify(p, None, CLIENT_DEAL)
    assert not ok and bad
    ok, bad, _ = verify_upd(parse_upd_text(text), CLIENT_DEAL)
    assert not ok and bad


# ───────────── сверка со сделкой ─────────────

ROW = ("68604", "СКБП-002989", "2026-11-25", "7804548657", None, 70000.0)


def test_correct_invoice_passes():
    p = parse_invoice_text(inv_text())
    assert verify(p, find_invoice([ROW], "2989", "2026-11-25"), CLIENT_DEAL) == (True, [], [])


def test_invoice_already_on_same_deal_passes_repeat():
    p = parse_invoice_text(inv_text())
    row = ROW[:4] + ("10",) + ROW[5:]
    assert verify(p, row, CLIENT_DEAL)[0]


def test_invoice_on_other_deal_refused():
    p = parse_invoice_text(inv_text())
    row = ROW[:4] + ("99",) + ROW[5:]
    ok, bad, _ = verify(p, row, CLIENT_DEAL)
    assert not ok and "другой сделке" in bad[0]


def test_deal_with_either_inn_accepted():
    """ИНН клиента бывает и в описании сделки, и в компании: достаточно любого."""
    p = parse_invoice_text(inv_text())
    deal = dict(CLIENT_DEAL, inns={"7805059786", "7804548657"})
    assert verify(p, ROW, deal)[0]


def test_deal_without_inn_refuses():
    ok, bad, _ = verify(parse_invoice_text(inv_text()), ROW, dict(CLIENT_DEAL, inns=set()))
    assert not ok and "нет ИНН" in bad[0]


def test_payer_in_crm_differs_from_file_refused():
    p = parse_invoice_text(inv_text())
    ok, bad, _ = verify(p, ROW[:3] + ("7700000000",) + ROW[4:], CLIENT_DEAL)
    assert not ok and "плательщик" in bad[0]


@pytest.mark.parametrize("expected,warned", [(70000.0, False), (70000.5, False), (22000.0, True), (None, False)])
def test_amount_is_only_a_warning(expected, warned):
    ok, bad, warn = verify(parse_invoice_text(inv_text()), ROW, dict(CLIENT_DEAL, expected_total=expected))
    assert ok and bool(warn) == warned


# ───────────── поиск счёта в CRM ─────────────

def test_find_invoice_ignores_leading_zeros_and_prefix():
    assert find_invoice([ROW], "2989", "2026-11-25") == ROW
    assert find_invoice([ROW], "СКБП-002989", "2026-11-25") == ROW
    assert find_invoice([ROW], "2989", "2026-11-26") is None          # другая дата
    assert find_invoice([ROW], "29890", "2026-11-25") is None         # другой номер
    assert find_invoice([ROW], "0", "2026-11-25") is None              # нулевой номер не подходит ко всему


def test_find_invoice_same_digits_two_organizations_picks_by_payer():
    other = ("70001", "МСК-002989", "2026-11-25", "7700000001", None, 5000.0)
    assert find_invoice([other, ROW], "2989", "2026-11-25", "7804548657") == ROW
    assert find_invoice([ROW, other], "2989", "2026-11-25", "7700000001") == other


def test_find_invoice_ambiguous_is_not_guessed():
    twin = ("70002", "МСК-002989", "2026-11-25", "7804548657", None, 70000.0)
    assert find_invoice([ROW, twin], "2989", "2026-11-25", "7804548657") is None


# ───────────── УПД ─────────────

UPD_HEADER = """Универсальный передаточный документ
Счет-фактура № 651 от 21 ноября 2026 г.            (1)
Продавец: ООО "СК ТЕХНОРЕСУРС"                      (2)
Покупатель: АО "ПЕТРОСТАЛЬ"   (6)
ИНН/КПП покупателя: 7805059786/780501001            (6б)
"""


@pytest.mark.parametrize("total_line,total", [
    ("Всего к оплате (9)                       22 000,00      3 666,67      22 000,00", 22000.0),
    ("Всего к оплате (9)    18 333,33   X   3 666,67   22 000,00", 22000.0),
    ("Всего к оплате (9)  22 000,00", 22000.0),
    ("Всего к оплате (9)  1 234 567,89  X  205 761,31  1 440 329,20", 1440329.20),
    ("Всего к оплате (9)", None),
])
def test_upd_total_is_the_last_amount_of_the_line(total_line, total):
    assert parse_upd_text(UPD_HEADER + total_line)["total"] == total


@pytest.mark.parametrize("header,num,date", [
    ("Счет-фактура № 651 от 21 ноября 2026 г.", "651", "2026-11-21"),
    ("Счёт-фактура №651 от 1 декабря 2026", "651", "2026-12-01"),
    ("Универсальный передаточный документ № 77/А от 21.11.2026", "77/А", "2026-11-21"),
    ("Универсальный передаточный документ, № 645 от 21.11.2026 (5а)", "645", "2026-11-21"),
    ("Документ об отгрузке № п/п 1 № 645 от 21.11.2026", "645", "2026-11-21"),
])
def test_upd_number_variants(header, num, date):
    p = parse_upd_text(header + "\nПокупатель: АО \"П\" (6)\nИНН/КПП покупателя: 7805059786/1 (6б)\n")
    assert (p["number"], p["date"]) == (num, date)


def test_upd_correct_passes_with_amount_check():
    p = parse_upd_text(UPD_HEADER + "Всего к оплате (9)    18 333,33   X   3 666,67   22 000,00")
    deal = {"id": "1", "number": "7", "inns": {"7805059786"}, "client": "Петросталь", "expected_total": 22000.0}
    assert verify_upd(p, deal) == (True, [], [])
    assert verify_upd(p, dict(deal, expected_total=30000.0))[2]       # расхождение суммы — только предупреждение


def test_upd_wrong_buyer_refused():
    p = parse_upd_text(UPD_HEADER)
    ok, bad, _ = verify_upd(p, dict(CLIENT_DEAL))
    assert not ok and "покупатель в УПД" in bad[0]
