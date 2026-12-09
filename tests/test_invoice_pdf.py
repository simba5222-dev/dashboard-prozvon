"""Счёт в PDF по данным 1С: сумма прописью, номер без префикса, НДС, отказ при нехватке данных (на документе ничего не угадываем)."""
import pytest

from app import invoice_pdf as ip


@pytest.mark.parametrize("amount, words", [
    (25000, "Двадцать пять тысяч рублей 00 копеек"), (74500, "Семьдесят четыре тысячи пятьсот рублей 00 копеек"),
    (42000, "Сорок две тысячи рублей 00 копеек"), (150000, "Сто пятьдесят тысяч рублей 00 копеек"),   # слова — с реальных печатных форм
    (1, "Один рубль 00 копеек"), (2.5, "Два рубля 50 копеек"), (11, "Одиннадцать рублей 00 копеек"), (21000, "Двадцать одна тысяча рублей 00 копеек"),
    (2000000, "Два миллиона рублей 00 копеек"), (1234567.89, "Один миллион двести тридцать четыре тысячи пятьсот шестьдесят семь рублей 89 копеек"),
])
def test_amount_words(amount, words):
    assert ip.amount_words(amount) == words


def test_print_number_and_money():
    assert ip.print_number("АВБП-000416") == "416" and ip.print_number("CКБП-002857") == "2857" and ip.print_number("408") == "408"
    assert ip.money(25000) == "25 000,00" and ip.money(27049.18) == "27 049,18" and ip.long_date("2026-11-28T00:00:00") == "28 ноября 2026 г."


def test_vat_line():
    assert ip._vat([{"vat": 27049.18, "vat_rate": "НДС22"}], True) == ("В том числе НДС 22%:", "27 049,18")
    assert ip._vat([{"vat": 0, "vat_rate": ""}], False) == ("Без налога (НДС)", "-")


def test_unknown_org_and_missing_data_refuse(tmp_path):
    with pytest.raises(ip.UnknownOrg):
        ip.render({"org_inn": "0000000000", "lines": [{"unit": "ч"}]}, tmp_path / "x.pdf")
    org = next(iter(ip.orgs()), None)
    if org:     # есть реальные образцы на этом сервере
        base = {"org_inn": org, "number": "X-000001", "date": "2026-11-01T00:00:00", "cp_address": "г Москва", "lines": [{"text": "t", "qty": 1, "price": 1, "sum": 1, "unit": "ч"}]}
        with pytest.raises(ip.MissingData):
            ip.render({**base, "lines": [{**base["lines"][0], "unit": ""}]}, tmp_path / "x.pdf")
        ip.render({**base, "cp_address": ""}, tmp_path / "noaddr.pdf")      # адрес покупателя не обязателен (решение владельца 09.12.2026)
        assert (tmp_path / "noaddr.pdf").stat().st_size > 1000
        ip.render(base, tmp_path / "ok.pdf")
        assert (tmp_path / "ok.pdf").stat().st_size > 1000
