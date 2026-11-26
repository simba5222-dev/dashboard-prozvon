"""От ответа помощника файлом до личного сообщения менеджеру (проверка 26.11.2026). Подставные MAX и CRM, настоящие таблицы."""
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import invoice_max as im
from app import payments_ui as pu

SUPPLIER = (Path(__file__).parent / "fixtures_supplier_invoice_ocr.txt").read_text(encoding="utf-8")


def good_invoice(buyer_inn="7804548657", number="2989"):
    return (f"Счет на оплату № {number} от 25 ноября 2026 г.\nПоставщик   ООО \"СК ТЕХНОРЕСУРС\", ИНН 7811634064\n"
            f"Покупатель      ООО \"ТЕХНОСТРОЙ\", ИНН {buyer_inn}, КПП 1\n   Всего к оплате:   70 000,00\n")


GOOD_UPD = ("Счет-фактура № 651 от 21 ноября 2026 г.   (1)\nПокупатель: ООО \"ТЕХНОСТРОЙ\" (6)\n"
            "ИНН/КПП покупателя: 7804548657/781401001   (6б)\nВсего к оплате (9)   58 333,33   X   11 666,67   70 000,00\n")


class Chat:
    def __init__(self): self.sent = []
    def send(self, **kw): self.sent.append(kw); return {"message": {"body": {"mid": f"o{len(self.sent)}"}}}
    def call(self, method, path, params=None, body=None): return {"messages": self.history} if path == "/messages" else {}
    history = []


class CRM:
    def __init__(self):
        self.patches = []
        self.deal = {"attributes": {"number": 66894, "description": "ИНН З: 7804548657", "customs": {"custom-27801": 70, "custom-83": 1000}},
                     "relationships": {"responsible": {"data": {"id": "U1"}}}}
        self.users = {"U1": {"first-name": "Иван", "last-name": "Быков"}}

    def get(self, path, **kw):
        parts = path.split("/")
        if parts[0] == "deals" and len(parts) == 2: return {"data": self.deal}
        if path.endswith("/companies"): return {"data": [{"attributes": {"name": "ООО ТЕХНОСТРОЙ", "inn": "7804548657"}}]}
        if parts[0] == "users": return {"data": {"attributes": self.users[parts[1]]}}
        raise AssertionError(path)

    def patch(self, path, body): self.patches.append((path, body)); return {}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = sqlite3.connect(str(tmp_path / "i.db"))
    db.executescript(pu.SCHEMA + im.SCHEMA + """
        CREATE TABLE invoice_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, deal_id TEXT, created_at TEXT, status TEXT, text TEXT, max_mid TEXT, error TEXT, kind TEXT DEFAULT 'invoice', total REAL);
        CREATE TABLE managers (vats_login TEXT, display_name TEXT, phone TEXT, active INTEGER DEFAULT 1, is_demo INTEGER DEFAULT 0, synergy_user TEXT);""")
    for col in ("url TEXT", "inv_id TEXT", "note TEXT", "kind TEXT NOT NULL DEFAULT 'invoice'"):
        db.execute(f"ALTER TABLE invoice_files ADD COLUMN {col}")
    db.execute("INSERT INTO managers VALUES ('bykov','Быков Сергей','+7 900 111-22-33',1,0,'U1')")
    db.execute("INSERT INTO inv_cache (id, number, issued, payer_inn, deal_id, amount) VALUES ('68604','СКБП-002989','2026-11-25','7804548657',NULL,70000)")
    db.commit()
    ctx = SimpleNamespace(db=db, mx=Chat(), crm=CRM(), text="")
    monkeypatch.setattr(pu, "sync_invoices", lambda *a, **k: 0)
    monkeypatch.setattr(im.httpx, "get", lambda url, **k: httpx.Response(200, content=b"%PDF", request=httpx.Request("GET", url)))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=ctx.text.encode()))
    return ctx


def add_file(env, mid="f1", kind="invoice", url="http://x/f.pdf", deal="D1"):
    env.db.execute("INSERT INTO invoice_files (file_mid, request_id, deal_id, filename, token, status, at, url, kind) VALUES (?,?,?,?,?, 'new', 'now', ?, ?)",
                   (mid, 1, deal, "счёт.pdf", "tok", url, kind))
    env.db.commit()


def status(env, mid="f1"):
    return env.db.execute("SELECT status, note FROM invoice_files WHERE file_mid=?", (mid,)).fetchone()


def run(env):
    im.process_new(env.db, env.mx, env.crm, "-1")


# ───────────── счёт ─────────────

def test_good_invoice_is_bound_to_deal_and_queued(env):
    env.text = good_invoice(); add_file(env); run(env)
    assert status(env)[0] == "pending"
    assert env.crm.patches[0][0] == "invoices/68604" and env.crm.patches[0][1]["data"]["relationships"]["deal"]["data"]["id"] == "D1"
    assert env.db.execute("SELECT deal_id FROM inv_cache WHERE id='68604'").fetchone()[0] == "D1"
    assert "привязан к сделке №66894" in env.mx.sent[-1]["text"]


def test_wrong_customer_is_rejected_and_nothing_changes(env):
    env.text = good_invoice(buyer_inn="7700000001"); add_file(env); run(env)
    assert status(env)[0] == "rejected" and env.crm.patches == [] and "не привязан" in env.mx.sent[-1]["text"]


def test_invoice_already_on_another_deal_rejected(env):
    env.db.execute("UPDATE inv_cache SET deal_id='D9'"); env.db.commit()
    env.text = good_invoice(); add_file(env); run(env)
    assert status(env)[0] == "rejected" and env.crm.patches == [] and "другой сделке" in status(env)[1]


def test_invoice_already_on_same_deal_is_not_patched_again(env):
    env.db.execute("UPDATE inv_cache SET deal_id='D1'"); env.db.commit()
    env.text = good_invoice(); add_file(env); run(env)
    assert status(env)[0] == "pending" and env.crm.patches == []


def test_scan_without_text_is_rejected_with_reason(env):
    env.text = ""; add_file(env); run(env)
    assert status(env)[0] == "rejected" and "не смог прочитать номер" in status(env)[1]


def test_invoice_not_in_crm_rejected(env):
    env.text = good_invoice(number="777"); add_file(env); run(env)
    assert status(env)[0] == "rejected" and "нет в CRM" in status(env)[1]


def test_suppliers_document_is_rejected(env):
    env.text = SUPPLIER; add_file(env); run(env)
    assert status(env)[0] == "rejected" and env.crm.patches == []


def test_missing_link_marks_failed_and_tells_group(env):
    add_file(env, url=""); run(env)
    assert status(env)[0] == "failed" and "Не смог проверить" in env.mx.sent[-1]["text"]


def test_crm_patch_failure_is_failed_not_pending(env):
    env.text = good_invoice(); add_file(env)
    def boom(path, body): raise httpx.HTTPStatusError("422", request=httpx.Request("PATCH", "http://x"), response=httpx.Response(422))
    env.crm.patch = boom
    run(env)
    assert status(env)[0] == "failed", "если CRM не приняла привязку, менеджеру счёт «как привязанный» уходить не должен"


def test_same_file_is_processed_once(env):
    env.text = good_invoice(); add_file(env); run(env); run(env)
    assert len(env.crm.patches) == 1


# ───────────── УПД ─────────────

def test_good_upd_writes_number_and_date_to_deal(env):
    env.text = GOOD_UPD; add_file(env, kind="upd"); run(env)
    (path, body), = env.crm.patches
    cu = body["data"]["attributes"]["customs"]
    assert path == "deals/D1" and cu["custom-26749"] == "651" and cu["custom-26750"].startswith("2026-11-21T00:00:00")
    assert status(env)[0] == "pending" and "Реализация № 651 от 21.11.2026" in env.mx.sent[-1]["text"]


def test_upd_amount_mismatch_is_warning_only(env):
    env.text = GOOD_UPD.replace("70 000,00", "50 000,00"); add_file(env, kind="upd"); run(env)
    assert status(env)[0] == "pending" and "сумма УПД" in env.mx.sent[-1]["text"]


@pytest.mark.parametrize("text,why", [("", "номер и дату"), (SUPPLIER, "ИНН покупателя"),
                                      (GOOD_UPD.replace("7804548657", "7700000001"), "покупатель в УПД")])
def test_bad_upd_writes_nothing(env, text, why):
    env.text = text; add_file(env, kind="upd"); run(env)
    assert status(env)[0] == "rejected" and env.crm.patches == []


def test_invoice_file_sent_in_reply_to_upd_request_is_not_accepted(env):
    env.text = good_invoice(); add_file(env, kind="upd"); run(env)
    assert status(env)[0] == "rejected" and env.crm.patches == []


def test_upd_file_sent_in_reply_to_invoice_request_is_not_accepted(env):
    env.text = GOOD_UPD; add_file(env, kind="invoice"); run(env)
    assert status(env)[0] == "rejected" and env.crm.patches == []


# ───────────── доставка менеджеру ─────────────

def pending(env, mid="f1", kind="invoice"):
    env.db.execute("INSERT INTO invoice_files (file_mid, request_id, deal_id, filename, token, status, at, kind) VALUES (?,?,?,?,?, 'pending','now',?)",
                   (mid, 1, "D1", "счёт.pdf", "tok", kind)); env.db.commit()


def test_not_connected_manager_waits_warns_once_then_gets_file(env):
    pending(env)
    im.deliver_pending(env.db, env.mx, env.crm, "-1"); im.deliver_pending(env.db, env.mx, env.crm, "-1")
    assert sum("ещё не подключил" in x.get("text", "") for x in env.mx.sent) == 1 and status(env)[0] == "pending"
    env.db.execute("INSERT INTO manager_max VALUES (555,'bykov','Быков Сергей','now')"); env.db.commit()
    im.deliver_pending(env.db, env.mx, env.crm, "-1")
    assert status(env)[0] == "sent" and env.mx.sent[-2]["user_id"] == 555 and "🧾 Счёт по сделке" in env.mx.sent[-2]["text"]
    n = len(env.mx.sent); im.deliver_pending(env.db, env.mx, env.crm, "-1")
    assert len(env.mx.sent) == n, "отправленный файл повторно не уходит"


def test_upd_goes_to_manager_with_its_own_caption(env):
    env.db.execute("INSERT INTO manager_max VALUES (555,'bykov','Быков Сергей','now')"); env.db.commit()
    pending(env, kind="upd"); im.deliver_pending(env.db, env.mx, env.crm, "-1")
    assert "📄 УПД по сделке" in env.mx.sent[-2]["text"]


def test_two_managers_with_same_crm_id_resolved_by_surname(env):
    env.db.execute("INSERT INTO managers VALUES ('muschenko','Мущенко Анна','+7 900 000-00-01',1,0,'U1')")
    env.db.execute("INSERT INTO manager_max VALUES (555,'bykov','Быков Сергей','now')"); env.db.commit()
    pending(env); im.deliver_pending(env.db, env.mx, env.crm, "-1")
    assert env.db.execute("SELECT manager_login FROM invoice_files").fetchone()[0] == "bykov" and status(env)[0] == "sent"


def test_unknown_responsible_is_reported_not_sent_to_wrong_person(env):
    env.db.execute("UPDATE managers SET synergy_user='U77'"); env.db.commit()
    pending(env); im.deliver_pending(env.db, env.mx, env.crm, "-1")
    assert status(env)[0] == "failed" and "не определил менеджера" in env.mx.sent[-1]["text"]


# ───────────── чтение группы ─────────────

def msg(mid, parent=None, files=1, sender=5, text=""):
    atts = [{"type": "file", "filename": f"f{i}.pdf", "payload": {"token": f"t{mid}{i}", "url": f"http://x/{mid}{i}"}} for i in range(files)]
    m = {"sender": {"user_id": sender}, "body": {"mid": mid, "attachments": atts, "text": text}}
    if parent:
        m["link"] = {"type": "reply", "message": {"mid": parent}}
    return m


def test_scan_group_takes_only_replies_with_file_to_our_requests(env):
    env.db.execute("INSERT INTO invoice_requests (deal_id, created_at, status, max_mid, kind) VALUES ('D1','now','sent','REQ1','invoice')")
    env.db.execute("INSERT INTO invoice_requests (deal_id, created_at, status, max_mid, kind) VALUES ('D2','now','sent','REQ2','upd')"); env.db.commit()
    env.mx.history = [msg("a1", "REQ1"),                 # ответ с файлом на наш запрос счёта
                      msg("a2", "REQ2"),                 # ответ на запрос УПД
                      msg("a3", "СТОРОННЕЕ"),            # ответ на чужое сообщение
                      msg("a4", None),                   # файл без ответа
                      msg("a5", "REQ1", files=0),        # ответ без файла
                      msg("a6", "REQ1", sender=99),      # сообщение самого бота
                      msg("a7", "REQ1", files=2)]        # два файла в одном сообщении
    new = im.scan_group(env.db, env.mx, "-1", bot_id=99)
    assert sorted(new) == ["a1", "a2", "a7"]
    kinds = dict(env.db.execute("SELECT file_mid, kind FROM invoice_files").fetchall())
    assert kinds == {"a1": "invoice", "a2": "upd", "a7": "invoice"}
    assert im.scan_group(env.db, env.mx, "-1", bot_id=99) == [], "прочитанное повторно не берётся"
    assert env.db.execute("SELECT filename FROM invoice_files WHERE file_mid='a7'").fetchone()[0] == "f0.pdf", \
        "из двух файлов в одном сообщении берётся только первый"


def test_invoice_amount_is_checked_against_the_request_not_the_cleared_deal(env):
    """После запроса поля сделки очищены: сумму для сверки берём из самого запроса (26.11.2026)."""
    env.crm.deal["attributes"]["customs"].pop("custom-27801")                       # поля очищены
    env.db.execute("INSERT INTO invoice_requests (id, deal_id, created_at, status, total, kind) VALUES (1,'D1','now','sent',50000,'invoice')")
    env.db.commit()
    env.text = good_invoice(); add_file(env); run(env)                               # в счёте 70 000, в запросе просили 50 000
    assert status(env)[0] == "pending" and "сумма счёта 70 000,00 ₽, а в запросе 50 000,00 ₽" in env.mx.sent[-1]["text"]


def test_amount_not_warned_when_it_matches_request(env):
    env.db.execute("INSERT INTO invoice_requests (id, deal_id, created_at, status, total, kind) VALUES (1,'D1','now','sent',70000,'invoice')")
    env.db.commit()
    env.text = good_invoice(); add_file(env); run(env)
    assert status(env)[0] == "pending" and "⚠️" not in env.mx.sent[-1]["text"]


def test_check_still_works_before_total_column_exists(env):
    """Сразу после обновления колонки `total` в базе ещё нет: проверка счёта обязана работать, а не падать."""
    env.db.execute("ALTER TABLE invoice_requests RENAME TO old"); env.db.execute(
        "CREATE TABLE invoice_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, deal_id TEXT, created_at TEXT, status TEXT, text TEXT, max_mid TEXT, error TEXT, kind TEXT DEFAULT 'invoice')")
    env.db.commit()
    env.text = good_invoice(); add_file(env); run(env)
    assert status(env)[0] == "pending"



# ───────────── команда помощника «не тот рапорт» ─────────────

@pytest.mark.parametrize("text,hit", [
    ("Менеджер приложил не тот рапорт", True), ("Неверный рапорт, переделайте", True), ("рапорт неправильный", True),
    ("Не тот рапорт!", True), ("рапорт от другой сделки, перепутан", True), ("ошибочный рапорт", True),
    ("Спасибо, УПД выставлю", False), ("рапорт получила", False), ("отчёт не тот", False), ("", False)])
def test_wrong_report_phrases(text, hit):
    assert bool(im.WRONG_REPORT.search(text)) is hit


def test_scan_commands_takes_text_reply_to_upd_request_once(env):
    env.db.execute("INSERT INTO invoice_requests (deal_id, created_at, status, max_mid, kind) VALUES ('D5','now','sent','REQ-UPD','upd')")
    env.db.execute("INSERT INTO invoice_requests (deal_id, created_at, status, max_mid, kind) VALUES ('D6','now','sent','REQ-INV','invoice')")
    env.db.commit()
    def reply(mid, parent, text, sender=5, name="Анна"):
        return {"sender": {"user_id": sender, "name": name}, "link": {"type": "reply", "message": {"mid": parent}}, "body": {"mid": mid, "text": text, "attachments": []}}
    env.mx.history = [reply("c1", "REQ-UPD", "Это не тот рапорт, сделка другая"),
                      reply("c2", "REQ-UPD", "Принято, делаю УПД"),                  # не команда
                      reply("c3", "REQ-INV", "не тот рапорт"),                        # ответ на запрос СЧЁТА, не УПД
                      reply("c4", "СТОРОННЕЕ", "не тот рапорт"),                      # чужое сообщение
                      reply("c5", "REQ-UPD", "не тот рапорт", sender=99)]            # сам бот
    cmds = im.scan_commands(env.db, env.mx, "-1", bot_id=99)
    assert [(c["deal_id"], c["mid"], c["who"]) for c in cmds] == [("D5", "c1", "Анна")]
    assert im.scan_commands(env.db, env.mx, "-1", bot_id=99) == [], "то же сообщение второй раз не берётся"


def test_callback_button_triggers_rejection(env, monkeypatch):
    calls = []
    from app import period_close
    monkeypatch.setattr(period_close, "helper_rejected", lambda conn, s, client, deal_id, who, reason: calls.append((deal_id, who, reason)) or "✅ Принято")
    upd = {"update_type": "message_callback", "callback": {"callback_id": "cb1", "payload": "wrong_report:3643670", "user": {"name": "Анна П."}}}
    im.handle_update(env.db, env.mx, env.crm, "-1", upd, settings=object())
    assert calls == [("3643670", "Анна П.", "помощник нажал «Рапорт не тот»")]
    assert env.mx.sent[-1]["chat_id"] == "-1" and "Принято" in env.mx.sent[-1]["text"]
    env.mx.sent.clear()
    im.handle_update(env.db, env.mx, env.crm, "-1", upd)           # без настроек (старый вызов) — не падает и ничего не делает
    assert calls and len(calls) == 1
