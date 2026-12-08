from app.cash_out import is_confirm, parse_request, ref_msg_id

T1 = ("Оплата за работу крана 06.12.2026 Койвисто (Приморск)\nЗаказчик частник\nИсполнитель АТП (платим в Бн)\n\n"
      "Просьба отправить залог исполнителю\n30000р\n+79523691585 сбер\nДмитрий Александрович П")
T2 = ("Оплата за песок, набережная реки монастырки 5\nЗаказчик- Частник\nИсполнитель- Частник\nПросьба перевести оплату 13500\n+7 (911) 020-01-08 Яндекс банк")


def test_deposit_request():
    r = parse_request(T1)
    assert r["kind"] == "Оплата исполнителю" and r["amount"] == 30000 and r["phone"] == "79523691585" and r["bank"] == "сбер"
    assert r["recipient"] == "Дмитрий Александрович П" and r["executor"] == "АТП" and "крана" in r["about"]


def test_payment_request():
    r = parse_request(T2)
    assert r["kind"] == "Оплата исполнителю" and r["amount"] == 13500 and r["phone"] == "79110200108" and r["bank"] == "яндекс"


def test_not_a_request():
    assert parse_request("Оплата за работу крана 30.11.2026 Всеволожск / Заказчик частник / Исполнитель ип савадян (платим в Бн)") is None
    assert parse_request("") is None


def test_ref_and_confirm():
    assert ref_msg_id("Возврат залога https://t.me/c/1356949772/17729") == 17729
    assert ref_msg_id("Возврат залога") is None
    assert is_confirm("✅") and is_confirm("Готово") and not is_confirm("✅ ну такое не хватает")
