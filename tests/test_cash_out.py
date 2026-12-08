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


def test_notes_archive(tmp_path):
    import sqlite3
    from app import cash_ui
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE zalogi_out (msg_id INTEGER PRIMARY KEY, requested_at TEXT, manager TEXT, kind TEXT, amount REAL, executor TEXT, phone TEXT, bank TEXT, recipient TEXT, about TEXT, text TEXT, confirmed_at TEXT, returned_msg_id INTEGER, returned_at TEXT, returned_amount REAL, loaded_at TEXT, returned_how TEXT)")
    c.execute("CREATE TABLE tg_senders (name TEXT PRIMARY KEY, user_id INTEGER, phone TEXT, crm_name TEXT, seen_at TEXT)")
    c.execute("INSERT INTO zalogi_out (msg_id, requested_at, manager, kind, amount, confirmed_at) VALUES (1, '2026-12-01T10:00:00+03:00', 'М', 'Залог исполнителю', 100, '2026-12-01T10:05:00+03:00')")
    c.execute(cash_ui.NOTES_SCHEMA)
    c.execute("INSERT INTO zalogi_notes (msg_id, comment, archived) VALUES (1, 'не возвратный', 1)")
    r = cash_ui._out_rows(c)[0]
    assert r["archived"] is True and r["comment"] == "не возвратный" and r["state"] == "sent"


def test_cz_seed_and_lists(tmp_path):
    import json, sqlite3
    from app import cz_ui
    seed = tmp_path / "cz.json"
    seed.write_text(json.dumps([{"name1c": "А ООО", "full": "ООО А", "inn": "7814406725", "spb": 0.2, "rop": 0.1, "msk": None, "comment": "x"}]), encoding="utf-8")
    cz_ui.SEED = seed
    c = sqlite3.connect(":memory:")
    assert cz_ui.cz_inns(c) == {"7814406725"}
    c.execute("UPDATE cz_companies SET active = 0")
    assert cz_ui.cz_inns(c) == set()          # убранные не считаются, повторного переноса из файла нет
    assert cz_ui._fields({"inn": "78 14406725", "name": "Б", "spb": "20"})["spb"] == 0.2
