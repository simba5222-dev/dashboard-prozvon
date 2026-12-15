"""Весь путь сделки одним сквозным сценарием (проверка 26.11.2026), на имитации CRM и MAX, ничего не уходит наружу:

запрос счёта → помощник присылает счёт → «Счет выставлен» → оплата разнесена → менеджер ставит часы → сделка на «Период закрыт» →
запрос УПД помощнику → новая сделка → перенос остатка (переплата платежами, долг поправкой) → статусы и этапы.
Цифры — из примера владельца: оплачено 500 000 ₽, 60 ч × 3 500 ₽ = 210 000 ₽, остаток 290 000 ₽."""
import sqlite3
import subprocess
import time
from types import SimpleNamespace

import httpx
import pytest

from app import invoice_max as im
from app import invoice_request as ir
from app import payments_ui as pu
from app import period_close as pc
from app import upd_request as ur
from tests.fake_synergy import FakeSynergy, status_error

INN = "7804548657"
STAGE_WORK, STAGE_CLOSED, STAGE_FINISHED, STAGE_NEW = "15770", "173", "6523", "119"


class Chat:
    """Всё, что бот написал в MAX: группа помощников и личные сообщения."""
    def __init__(self): self.sent = []
    def send(self, **kw): self.sent.append(kw); return {"message": {"body": {"mid": f"m{len(self.sent)}"}}}
    def upload_file(self, name, blob): return "tok"
    def send_file(self, token, **kw): self.sent.append({"file": token, **kw}); return {"message": {"body": {"mid": "mf"}}}
    def call(self, *a, **k): return {}
    def group(self): return [x for x in self.sent if x.get("chat_id")]
    def private(self): return [x for x in self.sent if x.get("user_id")]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    fake = FakeSynergy()
    chat = Chat()
    conn = pc.connect_db(ir.connect(str(tmp_path / "w.db")))
    conn.executescript(im.SCHEMA + """
        CREATE TABLE IF NOT EXISTS managers (vats_login TEXT, display_name TEXT, phone TEXT, active INTEGER DEFAULT 1, is_demo INTEGER DEFAULT 0, synergy_user TEXT);""")
    for col in ("url TEXT", "inv_id TEXT", "note TEXT", "kind TEXT NOT NULL DEFAULT 'invoice'"):
        conn.execute(f"ALTER TABLE invoice_files ADD COLUMN {col}")
    conn.execute("INSERT INTO managers VALUES ('bykov','Быков Иван','',1,0,'U1')")
    conn.execute("INSERT INTO manager_max VALUES (555,'bykov','Быков Иван','now')")
    conn.execute("INSERT INTO inv_cache (id, number, issued, payer_inn, deal_id, amount) VALUES ('I1','СКБП-002989','2026-11-25',?,NULL,70000)", (INN,))
    conn.commit()

    fake.add_invoice("I1", number="СКБП-002989")
    fake.users["U1"] = {"first-name": "Иван", "last-name": "Быков"}
    fake.companies["C1"] = {"name": "ООО ТЕХНОСТРОЙ", "inn": INN}
    fake.companies["1130931"] = {"name": "ООО ИСПОЛНИТЕЛЬ", "inn": "7810937348"}
    fake.add_deal("D1", 66877, customs={
        "custom-77": "СПб, пр-кт Славы", "custom-83": 3500.0, "custom-84": ["СК Техноресурс"], "custom-98": 1130931, "custom-99": 2750.0,
        "custom-102": ["СК Техноресурс"], "custom-103": ["БН"], "custom-11914": ["БН с НДС"], "custom-16356": INN, "custom-16357": "7810937348",
        "custom-27801": 60, "custom-27802": ["Час"], "custom-11912": "2026-11-16T00:00:00.000+03:00", "custom-11913": "2026-11-22T00:00:00.000+03:00",
        "custom-478": "16.11.2026 / 8 / 8", "custom-479": "22.11.2026 / 8 / 8"},
        rel={"stage": STAGE_WORK, "status": "67", "company": "C1", "responsible": "U1", "source": "S1", "stage-category": "19", "transport-type": "2"},
        description="ИНН З: " + INN + "<br>Ц наша: 3500<br>Адрес объекта: СПб, пр-кт Славы<br>Начало работ: 16.11.2026")
    fake.link("performers", "D1", {"type": "users", "id": "U1", "attributes": {}})
    fake.link("transports", "D1", {"type": "transports", "id": "T1", "attributes": {"brand": "Экскаватор 22 т", "customs": {}}, "relationships": {}})
    fake.link("orders", "D1", {"type": "orders", "id": "O1", "attributes": {}})
    fake.link("documents", "D1", {"attributes": {"name": "Рапорт 16-22.11.pdf", "download-link": "http://crm/rapport", "created-at": "2026-11-22T10:00:00"}})

    monkeypatch.setattr("app.collector.SynergyClient", lambda **k: fake)
    monkeypatch.setattr("app.invoice_max.Max", lambda *a, **k: chat)
    monkeypatch.setattr(ir, "send_max", lambda token, api, chat_id, text: chat.sent.append({"chat_id": chat_id, "text": text}) or "mid-1")
    monkeypatch.setattr(ur.httpx, "get", lambda url, **k: httpx.Response(200, content=b"%PDF-1.4 rapport", headers={"content-type": "application/pdf"}, request=httpx.Request("GET", url)))
    monkeypatch.setattr(im.httpx, "get", lambda url, **k: httpx.Response(200, content=b"%PDF", request=httpx.Request("GET", url)))
    monkeypatch.setattr(pu, "_delete", lambda cl, path: cl.delete(path))
    monkeypatch.setattr(pu, "_refresh_rows", lambda *a, **k: None)
    monkeypatch.setattr(pu, "_refresh_invoice_rows", lambda *a, **k: None)
    monkeypatch.setattr(pu, "deal_info", lambda *a, **k: {})
    monkeypatch.setattr(pu, "_client", lambda s: fake)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    owner_inbox = []
    monkeypatch.setattr(pc, "notify_owner", lambda s, text: owner_inbox.append(text))
    s = SimpleNamespace(db_path=str(tmp_path / "w.db"), synergy_url="u", synergy_api_token="t", synergy_min_interval_sec=0, synergy_retries=1,
                        invoice_max_send=True, max_token="T", max_api="http://max", invoice_chat_id="-1", invoice_fix_client=False,
                        invoice_freight_create=False, invoice_clear_fields=True, period_close_enabled=True, period_upd_auto=True,
                        period_create_deal=True, period_transfer=True, period_status=True, period_notify_manager=True, period_notify_user="1")
    return SimpleNamespace(fake=fake, chat=chat, conn=conn, s=s, tmp=tmp_path, owner=owner_inbox)


def status_of(w, deal):
    return w.fake.deals[deal]["rel"].get("status")


def paid_field(w, deal):
    return w.fake.deals[deal]["attributes"]["customs"].get(pu.FIELD_PAID)


def executed_on(w, deal):
    return round(sum(p["attributes"]["amount"] for p in w.fake.payments.values() if p["rel"]["deal"] == deal and p["attributes"]["status"] == "executed"), 2)


def request_invoice(w):
    ir._handle_locked("D1", w.s, w.conn)


def helper_replies_with_invoice(w, monkeypatch, inn=INN):
    text = (f"Счет на оплату № 2989 от 25 ноября 2026 г.\nПоставщик   ООО \"СК ТЕХНОРЕСУРС\", ИНН 7811634064\n"
            f"Покупатель      ООО \"ТЕХНОСТРОЙ\", ИНН {inn}, КПП 1\n   Всего к оплате:   210 000,00\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=text.encode()))
    w.conn.execute("INSERT INTO invoice_files (file_mid, request_id, deal_id, filename, token, status, at, url, kind) VALUES ('f1',1,'D1','счёт.pdf','tok','new','now','http://x/f','invoice')")
    w.conn.commit()
    im.process_new(w.conn, w.chat, w.fake, "-1", w.s)


def allocate_payment(w, amount=500000):
    w.fake.add_payment("P1", amount, number=7, description="из 1С")
    pu._allocate(w.s, "P1", {"user": "Бухгалтер", "parts": [{"deal_id": "D1", "amount": amount, "number": 66877}]})


def set_stage(w, deal, stage):
    w.fake.deals[deal]["rel"]["stage"] = stage


def close_period(w, stage=STAGE_CLOSED):
    set_stage(w, "D1", stage)
    sent = []
    out = pc.process(w.conn, w.s, w.fake, "D1", notify=sent.append)
    return out, sent


# ───────────── главный путь (ваш пример) ─────────────

def test_full_path_with_surplus_500k(world, monkeypatch):
    w = world
    # 1. менеджер нажал «Запросить счёт»
    request_invoice(w)
    assert "ИТОГО к счёту: 210 000 ₽" in w.chat.group()[0]["text"]
    assert "w" and w.chat.private()[0]["user_id"] == 555 and "на сумму 210 000 ₽" in w.chat.private()[0]["text"]
    cu = w.fake.deals["D1"]["attributes"]["customs"]
    assert "custom-27801" not in cu and "custom-27802" not in cu, "поля запроса очищены для следующего счёта"
    # 2. помощник прислал счёт → привязан, статус «Счет выставлен»
    helper_replies_with_invoice(w, monkeypatch)
    assert w.fake.invoices["I1"]["deal"] == "D1" and status_of(w, "D1") == pc.STATUS_INVOICED
    assert "привязан к сделке" in w.chat.group()[-1]["text"]   # статус «Счет выставлен» уже поставил сам запрос счёта (09.12.2026)
    # 3. клиент оплатил 500 000, бухгалтер разнёс платёж
    allocate_payment(w)
    assert paid_field(w, "D1") == 500000
    # 4. менеджер отметил 60 часов и перевёл сделку на «Период закрыт»
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    out, owner_msgs = close_period(w)
    assert out.startswith("✅ Закрытие периода"), out
    # --- УПД ушёл помощнику с рапортом и суммой
    upd = [x for x in w.chat.sent if "Запрос УПД" in x.get("text", "")]
    assert upd and "Сумма УПД: 210 000 ₽" in upd[0]["text"] and upd[0].get("file") == "tok"
    # --- новая сделка
    child = w.conn.execute("SELECT child_deal_id FROM period_closings WHERE deal_id='D1' AND stage_id='173'").fetchone()[0]
    c = w.fake.deals[child]
    assert c["rel"]["stage"] == STAGE_NEW and c["rel"]["company"] == "C1" and c["rel"]["responsible"] == "U1"
    ccu = c["attributes"]["customs"]
    assert ccu["custom-83"] == 3500.0 and ccu["custom-99"] == 2750.0 and ccu["custom-98"] == 1130931 and ccu["custom-16356"] == INN
    assert ccu["custom-11912"].startswith("2026-11-23") and "custom-11379" not in ccu and "custom-11913" not in ccu
    assert [x["id"] for x in w.fake.links["performers"][child]] == ["U1"] and [x["id"] for x in w.fake.links["transports"][child]] == ["T1"]
    assert [x["id"] for x in w.fake.links["orders"][child]] == ["O1"] and w.fake.links["deals"][child][0]["id"] == "D1"
    # --- деньги: 210 000 остались, 290 000 переехали
    assert executed_on(w, "D1") == 210000 and executed_on(w, child) == 290000
    assert paid_field(w, "D1") == 210000 and paid_field(w, child) == 290000
    assert w.fake.payments["P1"]["rel"]["invoice"] is None or w.fake.invoices["I1"]["deal"] == "D1"
    # остаток руб З новой сделки = Сумма платежей − Сумма З = 290 000 − 0
    assert paid_field(w, child) - (ccu.get("custom-11379") or 0) * ccu["custom-83"] == 290000
    # --- статусы
    assert status_of(w, "D1") == pc.STATUS_PAID and status_of(w, child) != pc.STATUS_DEBT
    assert w.fake.deals["D1"]["rel"]["stage"] == STAGE_CLOSED, "старая сделка остаётся на «Период закрыт»"
    # --- сообщения: владельцу и менеджеру
    assert "Сделано:" in owner_msgs[0] and "создана новая сделка" in owner_msgs[0] and "переплата 290 000 ₽ перенесена" in owner_msgs[0]
    assert any("Сделано:" in x["text"] for x in w.chat.private()), "менеджеру тоже пришёл итог"
    # --- повтор вебхука ничего не удваивает
    n_pay, n_deals = len(w.fake.payments), len(w.fake.deals)
    again, _ = close_period(w)
    assert "уже обработан" in again and len(w.fake.payments) == n_pay and len(w.fake.deals) == n_deals


def test_full_path_with_debt_150k(world, monkeypatch):
    w = world
    allocate_payment(w, 150000)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    out, owner = close_period(w)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    # долг 60 000 переехал: у старой остаток 0, у новой −60 000
    assert paid_field(w, "D1") == 210000 and paid_field(w, child) == -60000
    assert executed_on(w, "D1") == 150000, "настоящие платежи не тронуты, долг — поправка"
    assert status_of(w, "D1") == pc.STATUS_DEBT and status_of(w, child) == pc.STATUS_DEBT
    assert "долг 60 000 ₽ перенесён поправкой" in out
    # таймер пересчёта суммы платежей не затирает поправки
    from scripts import sync_deal_payments as sdp
    assert sdp.load_adjust(w.s.db_path) == {"D1": 60000.0, child: -60000.0}


def test_debt_and_surplus_chain_two_periods(world, monkeypatch):
    """Цепочка: переплата 290 000 уехала в сделку-продолжение; там ещё период (40 ч), остаток снова переезжает дальше."""
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings WHERE deal_id='D1'").fetchone()[0]
    w.fake.deals[child]["attributes"]["customs"]["custom-11379"] = 40       # 40 × 3 500 = 140 000, оплачено 290 000
    w.fake.deals[child]["attributes"]["customs"]["custom-478"] = "23.11.2026 / 8 / 8"
    w.fake.link("documents", child, {"attributes": {"name": "Рапорт 23-29.11.pdf", "download-link": "http://crm/rapport2", "created-at": "2026-11-29T10:00:00"}})
    set_stage(w, child, STAGE_CLOSED)
    out = pc.process(w.conn, w.s, w.fake, child)
    grand = w.conn.execute("SELECT child_deal_id FROM period_closings WHERE deal_id=?", (child,)).fetchone()[0]
    assert paid_field(w, child) == 140000 and paid_field(w, grand) == 150000 and executed_on(w, "D1") == 210000
    assert executed_on(w, child) + executed_on(w, grand) + executed_on(w, "D1") == 500000, "всего оплачено осталось 500 000"


def test_work_finished_no_new_deal_but_status_and_upd(world):
    w = world
    allocate_payment(w, 100000)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    before = len(w.fake.deals)
    out, owner = close_period(w, STAGE_FINISHED)
    assert len(w.fake.deals) == before, "на «Работа завершена» новая сделка не создаётся"
    assert status_of(w, "D1") == pc.STATUS_DEBT
    assert any("Запрос УПД" in x.get("text", "") for x in w.chat.sent)
    assert "создана новая сделка" not in owner[0]


def test_work_finished_with_surplus_keeps_money_on_the_deal(world):
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    before = len(w.fake.payments)
    close_period(w, STAGE_FINISHED)
    assert len(w.fake.payments) == before and executed_on(w, "D1") == 500000 and status_of(w, "D1") == pc.STATUS_PAID


# ───────────── платежи со счетами, несколько платежей ─────────────

def test_surplus_carry_with_invoice_linked_payment_unlinks_invoice_safely(world):
    w = world
    w.fake.add_invoice("I1", deal="D1")
    w.fake.add_payment("P1", 500000, number=7)
    pu._allocate(w.s, "P1", {"user": "Б", "parts": [{"deal_id": "D1", "amount": 500000, "number": 66877, "invoice_id": "I1"}]})
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert executed_on(w, "D1") == 210000 and executed_on(w, child) == 290000
    assert w.fake.invoices["I1"]["deal"] == "D1", "счёт остаётся за старой сделкой"
    moved = [p for p in w.fake.payments.values() if p["rel"]["deal"] == child]
    assert moved and all(p["rel"]["invoice"] is None for p in moved), "у перенесённой части счёта нет: сделка счёта чужая"


def test_two_payments_newest_moves_whole_oldest_is_cut(world):
    w = world
    w.fake.add_payment("P1", 300000, number=1); w.fake.payments["P1"]["attributes"]["operation-accounted-at"] = "2026-11-01T10:00:00.000+03:00"
    w.fake.add_payment("P2", 200000, number=2); w.fake.payments["P2"]["attributes"]["operation-accounted-at"] = "2026-11-10T10:00:00.000+03:00"
    pu._allocate(w.s, "P1", {"parts": [{"deal_id": "D1", "amount": 300000, "number": 1}]})
    pu._allocate(w.s, "P2", {"parts": [{"deal_id": "D1", "amount": 200000, "number": 1}]})
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert w.fake.payments["P2"]["rel"]["deal"] == child, "новый платёж переехал целиком"
    assert w.fake.payments["P1"]["rel"]["deal"] == "D1" and w.fake.payments["P1"]["attributes"]["amount"] == 210000, "из старого вырезано 90 000"
    assert executed_on(w, "D1") == 210000 and executed_on(w, child) == 290000
    assert len([p for p in w.fake.payments.values() if p["rel"]["deal"] == child]) == 2, "у новой сделки: целый P2 и часть P1"


# ───────────── сбои и откаты ─────────────

def test_failure_in_transfer_rolls_back_payments_and_can_be_resumed(world):
    w = world
    w.fake.add_payment("P1", 300000, number=1); w.fake.payments["P1"]["attributes"]["operation-accounted-at"] = "2026-11-01T10:00:00.000+03:00"
    w.fake.add_payment("P2", 200000, number=2); w.fake.payments["P2"]["attributes"]["operation-accounted-at"] = "2026-11-10T10:00:00.000+03:00"
    pu._allocate(w.s, "P1", {"parts": [{"deal_id": "D1", "amount": 300000, "number": 1}]})
    pu._allocate(w.s, "P2", {"parts": [{"deal_id": "D1", "amount": 200000, "number": 1}]})
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60

    def boom(op, path, body):
        if op == "PATCH" and path == "invoice-payments/P1" and (body["data"].get("attributes") or {}).get("amount") is not None:
            raise status_error(500)
    w.fake.fail = boom
    out, owner = close_period(w)
    assert "ОСТАНОВЛЕНО" in owner[0] or "ОСТАНОВЛЕНО" in out
    assert executed_on(w, "D1") == 500000, "всё вернулось на старую сделку"
    assert w.fake.payments["P2"]["rel"]["deal"] == "D1" and w.fake.payments["P1"]["attributes"]["amount"] == 300000
    assert w.conn.execute("SELECT status FROM period_closings").fetchone()[0] == "failed"
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert child, "новая сделка создана и запомнена"
    n_deals = len(w.fake.deals)
    w.fake.fail = None
    out = pc.process(w.conn, w.s, w.fake, "D1", resume=True)
    assert len(w.fake.deals) == n_deals, "при продолжении вторая сделка не создаётся"
    assert executed_on(w, "D1") == 210000 and executed_on(w, child) == 290000
    assert w.conn.execute("SELECT status FROM period_closings").fetchone()[0] == "done"


def test_resume_does_nothing_when_nothing_failed(world):
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    assert "продолжать нечего" in pc.process(w.conn, w.s, w.fake, "D1", resume=True)


def _fail_deal_creation(w, code):
    real = w.fake.post_once
    def fail_deal(path, payload):
        if path == "deals":
            raise status_error(code)
        return real(path, payload)
    w.fake.post_once = fail_deal
    return real


def test_new_deal_unknown_failure_is_not_retried_blindly(world):
    """503: сделка могла создаться. Деньги не переносим, повторно сами не создаём, зовём человека."""
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    real = _fail_deal_creation(w, 503)
    out, owner = close_period(w)
    assert w.conn.execute("SELECT status, child_state FROM period_closings").fetchone() == ("failed", "failed")
    assert executed_on(w, "D1") == 500000 and "ОСТАНОВЛЕНО" in owner[0]
    w.fake.post_once = real
    n = len(w.fake.deals)
    out = pc.process(w.conn, w.s, w.fake, "D1", resume=True)
    assert len(w.fake.deals) == n, "вторую сделку вслепую не создаём"
    assert "уже начиналось" in out or "ошибка" in out or "ОСТАНОВЛЕНО" in out
    assert executed_on(w, "D1") == 500000


def test_new_deal_client_error_can_be_resumed_safely(world):
    """422: сделка точно не создана; после исправления причины продолжаем, и всё доходит до конца."""
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    real = _fail_deal_creation(w, 422)
    close_period(w)
    assert w.conn.execute("SELECT child_state FROM period_closings").fetchone()[0] == "failed_safe"
    w.fake.post_once = real
    pc.process(w.conn, w.s, w.fake, "D1", resume=True)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert child and executed_on(w, child) == 290000 and executed_on(w, "D1") == 210000


def test_switches_off_means_nothing_changes(world):
    w = world
    w.s.period_upd_auto = w.s.period_create_deal = w.s.period_transfer = w.s.period_status = False
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    before = (len(w.fake.deals), len(w.fake.payments), status_of(w, "D1"))
    out, owner = close_period(w)
    assert "ПОКАЗ" in out and (len(w.fake.deals), len(w.fake.payments), status_of(w, "D1")) == before
    assert not any("Запрос УПД" in x.get("text", "") for x in w.chat.sent)


def test_status_invoiced_does_not_override_debt_or_paid(world, monkeypatch):
    w = world
    w.fake.deals["D1"]["rel"]["status"] = pc.STATUS_DEBT
    helper_replies_with_invoice(w, monkeypatch)
    assert status_of(w, "D1") == pc.STATUS_DEBT and "уже стоит" in w.chat.group()[-1]["text"].lower()



# ───────────── нет рапорта / рапорт не тот: возврат этапа ─────────────

def remove_report(w, deal="D1"):
    w.fake.links["documents"][deal] = []


def test_missing_report_returns_deal_and_does_nothing_else(world):
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    remove_report(w)
    out, owner = close_period(w)
    d = w.fake.deals["D1"]
    assert d["rel"]["stage"] == STAGE_WORK, "сделка вернулась на «Работаем»"
    assert d["rel"]["status"] == "4130", "статус не менялся (после разноски платежа он «Оплачено»)"
    assert len(w.fake.deals) == 1 and executed_on(w, "D1") == 500000 and len(w.fake.payments) == 1, "новая сделка и перенос не делались"
    assert not any("Запрос УПД" in x.get("text", "") for x in w.chat.sent), "помощнику УПД не отправлялся"
    msg = w.chat.private()[-1]
    assert msg["user_id"] == 555 and "возвращена на этап «Работаем»" in msg["text"] and "нет файлов" in msg["text"] and "Прикрепите рапорт" in msg["text"]
    assert owner and "возвращена" in owner[0]
    assert w.conn.execute("SELECT status FROM period_closings").fetchone()[0] == "reverted"


def test_after_attaching_report_the_second_close_goes_through(world):
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    docs = list(w.fake.links["documents"]["D1"])
    remove_report(w)
    close_period(w)
    w.fake.links["documents"]["D1"] = docs                     # менеджер прикрепил рапорт и снова перевёл сделку
    out, owner = close_period(w)
    assert out.startswith("✅ Закрытие периода")
    assert any("Запрос УПД" in x.get("text", "") for x in w.chat.sent)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert child and executed_on(w, "D1") == 210000 and executed_on(w, child) == 290000


def test_locked_deal_is_unlocked_before_return(world):
    w = world
    w.s.period_unlock_field, w.s.period_unlock_value = "custom-LOCK", ""
    w.fake.lock_field = "custom-LOCK"
    w.fake.deals["D1"]["attributes"]["customs"]["custom-LOCK"] = "Да"
    remove_report(w)
    out, owner = close_period(w)
    d = w.fake.deals["D1"]
    assert d["rel"]["stage"] == STAGE_WORK and "custom-LOCK" not in d["attributes"]["customs"], "запрет снят, этап возвращён"
    assert w.conn.execute("SELECT status FROM period_closings").fetchone()[0] == "reverted"


def test_locked_deal_without_known_unlock_is_reported_not_silent(world):
    w = world
    w.fake.lock_field = "custom-LOCK"
    w.fake.deals["D1"]["attributes"]["customs"]["custom-LOCK"] = "Да"
    remove_report(w)
    out, owner = close_period(w)
    assert w.fake.deals["D1"]["rel"]["stage"] == STAGE_CLOSED, "CRM не дала сменить этап"
    assert "вернуть этап «Работаем» не удалось" in out and "вручную" in out
    row = w.conn.execute("SELECT status, note FROM period_closings").fetchone()
    assert row[0] == "reverted" and "НЕ возвращён" in row[1], "ничего не делали: повторное закрытие после ручного исправления — новое событие"
    assert "вернуть этап" in w.chat.private()[-1]["text"], "менеджер узнал"


def _full_close(w):
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    return w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]


def test_helper_says_wrong_report_everything_is_undone(world):
    """Помощник заметил не тот рапорт уже после закрытия: платежи, статус и новая сделка откатываются, этап возвращается."""
    w = world
    child = _full_close(w)
    assert executed_on(w, child) == 290000 and status_of(w, "D1") == pc.STATUS_PAID
    answer = pc.helper_rejected(w.conn, w.s, w.fake, "D1", "Анна П.", "помощник нажал «Рапорт не тот»")
    assert "Принято" in answer and "возвращена на этап «Работаем»" in answer
    d = w.fake.deals["D1"]
    assert d["rel"]["stage"] == STAGE_WORK and d["rel"]["status"] == "4130", "этап и прежний статус вернулись (после разноски платежа «Оплачено»)"
    assert executed_on(w, "D1") == 500000 and len(w.fake.payments) == 1, "платёж собран обратно, лишних частей нет"
    assert w.fake.payments["P1"]["attributes"]["amount"] == 500000 and w.fake.deals[child]["rel"]["stage"] == "121", "новая сделка в КОРЗИНЕ"
    assert paid_field(w, "D1") == 500000
    assert w.conn.execute("SELECT status, child_state FROM period_closings").fetchone() == ("reverted", "discarded")
    msg = [x for x in w.chat.private() if "Помощник (Анна П.)" in x["text"]]
    assert msg and "Отменено:" in msg[0]["text"] and "Прикрепите правильный рапорт" in msg[0]["text"]
    assert w.owner and "Помощник (Анна П.)" in w.owner[-1], "владелец тоже уведомлён"
    assert "Не нашёл закрытие" in pc.helper_rejected(w.conn, w.s, w.fake, "D1", "Анна П.", "повтор")


def test_wrong_report_then_correct_report_second_close(world):
    w = world
    _full_close(w)
    pc.helper_rejected(w.conn, w.s, w.fake, "D1", "Анна П.", "рапорт не тот")
    out, _ = close_period(w)
    assert out.startswith("✅")
    child2 = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert executed_on(w, "D1") == 210000 and executed_on(w, child2) == 290000
    assert sum(1 for d in w.fake.deals.values() if d["rel"].get("stage") == STAGE_NEW) == 1, "активная новая сделка одна, старая в корзине"


def test_wrong_report_undoes_debt_adjustments(world):
    w = world
    allocate_payment(w, 150000)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    child = w.conn.execute("SELECT child_deal_id FROM period_closings").fetchone()[0]
    assert paid_field(w, child) == -60000
    pc.helper_rejected(w.conn, w.s, w.fake, "D1", "Анна П.", "рапорт не тот")
    assert paid_field(w, "D1") == 150000, "поправка снята: сумма платежей снова настоящая"
    assert pc.adjustment_sum(w.conn, "D1") == 0 and pc.adjustment_sum(w.conn, child) == 0
    assert status_of(w, "D1") == "4130"   # после разноски платежа «Оплачено», откат закрытия его не меняет


def test_new_deal_with_hours_is_not_discarded(world):
    w = world
    child = _full_close(w)
    w.fake.deals[child]["attributes"]["customs"]["custom-11379"] = 5          # менеджер уже внёс часы в продолжение
    answer = pc.helper_rejected(w.conn, w.s, w.fake, "D1", "Анна П.", "рапорт не тот")
    assert w.fake.deals[child]["rel"]["stage"] == STAGE_NEW, "сделку с часами не трогаем"
    msg = [x for x in w.chat.private() if "Помощник (Анна П.)" in x["text"]][0]["text"]
    assert "уже есть часы" in msg


def test_failed_stage_return_after_wrong_report_is_reported(world):
    w = world
    _full_close(w)
    w.fake.lock_field = "custom-LOCK"
    w.fake.deals["D1"]["attributes"]["customs"]["custom-LOCK"] = "Да"
    answer = pc.helper_rejected(w.conn, w.s, w.fake, "D1", "Анна П.", "рапорт не тот")
    assert "этап вернуть не удалось" in answer
    row = w.conn.execute("SELECT status, note FROM period_closings").fetchone()
    assert row[0] == "reverted" and "НЕ возвращён" in row[1], "откат уже сделан, повторное закрытие возможно"


def test_upd_request_has_wrong_report_button(world):
    w = world
    allocate_payment(w)
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    sent_files = []
    orig = w.chat.send_file
    w.chat.send_file = lambda token, **kw: (sent_files.append(kw), orig(token, **kw))[1]
    close_period(w)
    kb = sent_files[0]["extra"][0]
    assert kb["type"] == "inline_keyboard" and kb["payload"]["buttons"][0][0]["payload"] == "wrong_report:D1"


def test_stage_return_is_verified_with_relationships_requested(world):
    """Регрессия 26.11: Synergy отдаёт этап сделки только при include=stage; без него проверка возврата ложно писала «не удалось»."""
    w = world
    remove_report(w)
    out, owner = close_period(w)
    assert "не удалось" not in out and "возвращена на этап «Работаем»" in out
    assert w.fake.deals["D1"]["rel"]["stage"] == STAGE_WORK
    plain = w.fake.get("deals/D1")["data"]["relationships"]["stage"]
    assert "data" not in plain, "имитация честная: без include данных о связи нет"


def test_failed_return_does_not_block_the_next_close(world):
    w = world
    w.fake.lock_field = "custom-LOCK"
    w.fake.deals["D1"]["attributes"]["customs"]["custom-LOCK"] = "Да"
    docs = list(w.fake.links["documents"]["D1"])
    remove_report(w)
    close_period(w)                                     # вернуть не вышло, но запись не должна «залипнуть»
    w.fake.deals["D1"]["attributes"]["customs"].pop("custom-LOCK")
    w.fake.links["documents"]["D1"] = docs              # менеджер снял запрет, приложил рапорт, снова перевёл на этап
    out, _ = close_period(w)
    assert out.startswith("✅ Закрытие периода")


def test_undo_allocation_refused_after_period_close_carried_part(world):
    """Отмена разноски после «переноса остатка» задвоила бы деньги (100 000 + вырезанные 30 000): теперь отказ, ничего не тронуто."""
    w = world
    w.fake.add_payment("P1", 500000, number=7)
    pu._allocate(w.s, "P1", {"user": "Б", "parts": [{"deal_id": "D1", "amount": 500000, "number": 66877}]})
    w.fake.deals["D1"]["attributes"]["customs"]["custom-11379"] = 60
    close_period(w)
    before = executed_on(w, "D1"), sum(1 for _ in w.fake.payments)
    with pytest.raises(pu._UserError, match="перенесена в другую сделку"):
        pu._undo(w.s, "P1", {})
    assert (executed_on(w, "D1"), sum(1 for _ in w.fake.payments)) == before



def test_closing_without_monitoring_is_rejected(world):
    cu = world.fake.deals["D1"]["attributes"]["customs"]
    cu.pop("custom-478"); cu.pop("custom-479")
    out, _ = close_period(world)
    assert "Мониторинге" in out and "возвращена" in out and "заполните «Мониторинг»" in out.lower().replace("З", "з", 1) or "аполните «Мониторинг»" in out
