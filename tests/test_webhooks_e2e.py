"""Вебхуки «Запросить Счет» и «Запросить УПД» целиком, на подставных CRM и MAX (проверка 26.11.2026). Ничего не уходит наружу."""
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from app import invoice_request as ir
from app import upd_request as ur


class CRM:
    def __init__(self, deal=None, docs=None, freight_posts=None):
        self.deal = deal or {"id": "D1", "attributes": {"number": 66894, "description": "ИНН З: 7804548657<br>Ц наша: 9000<br>Адрес объекта: Москва<br>Начало работ: 27.11.2026",
                                                         "customs": {"custom-27801": 4, "custom-27802": ["Час"], "custom-83": 9000}},
                             "relationships": {"responsible": {"data": {"id": "U1"}}, "contact": {"data": None}, "company": {"data": {"id": "C1"}}}}
        self.docs = docs or []
        self.calls = []

    def get(self, path, **kw):
        self.calls.append(path)
        parts = path.split("/")
        if parts[0] == "deals" and len(parts) == 2:
            return {"data": self.deal}
        if parts[0] == "users":
            return {"data": {"attributes": {"first-name": "Иван", "last-name": "Быков"}}}
        if path.endswith("/performers"):
            return {"data": []}
        if path.endswith("/companies"):
            return {"data": [{"attributes": {"name": "ООО ТЕХНОСТРОЙ", "inn": "7804548657"}}]}
        if path.endswith("/transports"):
            return {"data": [{"attributes": {"brand": "Автокран 25 т", "customs": {}}, "relationships": {}}], "included": []}
        if path.endswith("/documents"):
            return {"data": self.docs}
        if parts[0] == "companies":
            return {"data": {"attributes": {"name": "ООО РПК", "inn": "4703183323"}}}
        raise AssertionError(path)

    clear_mode = "ok"          # ok | lists_need_empty_list | never
    patches = []

    def patch(self, path, body):
        """Запись в сделку: очистка полей. Списки Synergy иногда не принимает как null — режим `lists_need_empty_list`."""
        CRM.patches.append((path, body))
        parts = path.split("/")
        assert parts[0] == "deals" and len(parts) == 2, f"неожиданная запись {path}"
        cu = self.deal["attributes"]["customs"]
        for k, v in (body["data"]["attributes"].get("customs") or {}).items():
            if self.clear_mode == "never":
                continue
            if self.clear_mode == "lists_need_empty_list" and k in ("custom-27802", "custom-30793", "custom-30796") and v is None:
                continue
            if v is None or v == [] or v == "":
                cu.pop(k, None)
            else:
                cu[k] = v
        return {}


class FakeMax:
    sent = []

    def __init__(self, *a, **k): pass
    def send(self, **kw): FakeMax.sent.append(kw); return {"message": {"body": {"mid": "m1"}}}
    def upload_file(self, name, blob): FakeMax.sent.append({"upload": (name, len(blob))}); return "tok"
    def send_file(self, token, **kw): FakeMax.sent.append({"file": token, **kw}); return {"message": {"body": {"mid": "m2"}}}


def settings(tmp_path, send=True):
    return SimpleNamespace(db_path=str(tmp_path / "w.db"), synergy_url="u", synergy_api_token="t", synergy_min_interval_sec=0, synergy_retries=1,
                           invoice_max_send=send, max_token="T", max_api="http://max", invoice_chat_id="-1", invoice_fix_client=False,
                           invoice_freight_create=False)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    FakeMax.sent = []
    CRM.patches = []
    crm = CRM()
    monkeypatch.setattr("app.collector.SynergyClient", lambda **k: crm)
    monkeypatch.setattr(ir, "send_max", lambda token, api, chat, text: FakeMax.sent.append({"text": text}) or "mid-1")
    monkeypatch.setattr("app.invoice_max.Max", FakeMax)
    ctx = SimpleNamespace(crm=crm, s=settings(tmp_path), conn=ir.connect(str(tmp_path / "w.db")), tmp=tmp_path)
    return ctx


def rows(env, kind=None):
    c = sqlite3.connect(env.s.db_path)
    return c.execute("SELECT status, kind, error FROM invoice_requests" + (f" WHERE kind='{kind}'" if kind else "")).fetchall()


# ───────────── замок вебхука ─────────────

def test_webhook_claim_blocks_second_call_and_expires(tmp_path):
    c = ir.connect(str(tmp_path / "x.db"))
    assert ir.claim_webhook(c, "invoice", "D1") is True
    assert ir.claim_webhook(c, "invoice", "D1") is False
    assert ir.claim_webhook(c, "upd", "D1") is True            # УПД и счёт по одной сделке независимы
    ir.release_webhook(c, "invoice", "D1")
    assert ir.claim_webhook(c, "invoice", "D1") is True
    c.execute("UPDATE webhook_busy SET ts = ?", (time.time() - 1000,)); c.commit()
    assert ir.claim_webhook(c, "invoice", "D1") is True        # брошенный замок (процесс упал) не блокирует навсегда


# ───────────── запрос счёта ─────────────

def test_invoice_request_sent_once_with_all_fields(env):
    ir._handle_locked("D1", env.s, env.conn)
    text = FakeMax.sent[0]["text"]
    assert "Запрос счёта по сделке №66894" in text and "ООО ТЕХНОСТРОЙ ИНН : 7804548657" in text and "Автокран 25 т" in text
    assert "Менеджер(ы): Иван Быков" in text and "Кол-во ед: 4" in text and "Ц наша: 9000" in text
    assert rows(env) == [("sent", "invoice", None)]
    ir._handle_locked("D1", env.s, env.conn)                    # то же нажатие ещё раз
    assert len(FakeMax.sent) == 1, "повторный запрос не должен слать второе сообщение"


def test_invoice_changed_deal_is_a_new_request(env):
    ir._handle_locked("D1", env.s, env.conn)
    env.crm.deal["attributes"]["customs"]["custom-27801"] = 6
    ir._handle_locked("D1", env.s, env.conn)
    assert len(FakeMax.sent) == 1, "двойной вебхук в ту же секунду гасится"
    old = (ir.datetime.now(ir.timezone.utc) - ir.timedelta(seconds=30)).isoformat()
    env.conn.execute("UPDATE invoice_requests SET created_at = ?", (old,)); env.conn.commit()      # прошло 30 секунд
    ir._handle_locked("D1", env.s, env.conn)
    assert len(FakeMax.sent) == 2 and "Кол-во ед: 6" in FakeMax.sent[1]["text"]


def test_invoice_dry_when_sending_disabled(env):
    env.s.invoice_max_send = False
    ir._handle_locked("D1", env.s, env.conn)
    assert FakeMax.sent == [] and rows(env) == [("dry", "invoice", None)]


def test_invoice_max_failure_is_recorded_not_lost(env, monkeypatch):
    def boom(*a, **k): raise RuntimeError("MAX HTTP 500")
    monkeypatch.setattr(ir, "send_max", boom)
    ir._handle_locked("D1", env.s, env.conn)
    assert rows(env)[0][0] == "failed" and "500" in rows(env)[0][2]


def test_invoice_with_freight_is_blocked_when_creation_disabled(env):
    cu = env.crm.deal["attributes"]["customs"]
    cu.update({"custom-30793": ["Трал"], "custom-30796": ["2"], "custom-30795": 9000})
    ir._handle_locked("D1", env.s, env.conn)
    assert len(FakeMax.sent) == 1 and "НЕ отправлен" in FakeMax.sent[0]["text"]
    assert rows(env)[0][0] == "blocked"


def test_invoice_freight_without_price_still_sends_but_warns(env):
    """Менеджер выбрал «Трал», но не указал цену: запрос уходит, в нём предупреждение, сделки на перевозку не создаются."""
    cu = env.crm.deal["attributes"]["customs"]
    cu.update({"custom-30793": ["Трал"], "custom-30796": ["2"]})
    ir._handle_locked("D1", env.s, env.conn)
    assert "Доставка: не указана цена рейса" in FakeMax.sent[0]["text"]


# ───────────── запрос УПД ─────────────

def doc(name, created="2026-11-25T10:00:00", link="http://crm/f"):
    return {"attributes": {"name": name, "download-link": link, "created-at": created}}


def test_upd_no_documents_at_all(env):
    ur._handle_locked("D1", env.s, env.conn)
    r = rows(env, "upd")[0]
    assert r[0] == "noreport" and "нет файлов" in r[2] and "нет файлов" in FakeMax.sent[0]["text"]


def test_upd_several_files_none_named_report_still_counts(env, monkeypatch):
    env.crm.docs = [doc("Акт.pdf"), doc("Фото.jpg")]
    monkeypatch.setattr(ur.httpx, "get", lambda url, **k: httpx.Response(200, content=b"%PDF-1.4 data", headers={"content-type": "application/pdf"}, request=httpx.Request("GET", url)))
    ur._handle_locked("D1", env.s, env.conn)
    assert rows(env, "upd")[0][0] == "sent"


def test_upd_report_sent_to_helper(env, monkeypatch):
    env.crm.docs = [doc("Рапорт 25.11.pdf")]
    monkeypatch.setattr(ur.httpx, "get", lambda url, **k: httpx.Response(200, content=b"%PDF-1.4 data", headers={"content-type": "application/pdf"}, request=httpx.Request("GET", url)))
    ur._handle_locked("D1", env.s, env.conn)
    assert rows(env, "upd")[0][0] == "sent" and any("file" in x for x in FakeMax.sent) and any("upload" in x for x in FakeMax.sent)


@pytest.mark.parametrize("resp,why", [
    (httpx.Response(404, content=b"nf"), "404"),
    (httpx.Response(200, content=b""), "пустой"),
    (httpx.Response(200, content="<html>Войдите</html>".encode(), headers={"content-type": "text/html"}), "веб-страницу"),
    (httpx.Response(200, content=b"<!DOCTYPE html><body>", headers={"content-type": "application/octet-stream"}), "веб-страницу"),
])
def test_upd_bad_download_is_not_forwarded_as_report(env, monkeypatch, resp, why):
    env.crm.docs = [doc("Рапорт.pdf")]
    monkeypatch.setattr(ur.httpx, "get", lambda url, **k: httpx.Response(resp.status_code, content=resp.content, headers=resp.headers, request=httpx.Request("GET", url)))
    ur._handle_locked("D1", env.s, env.conn)
    r = rows(env, "upd")[0]
    assert r[0] == "failed" and why in r[2] and not any("file" in x for x in FakeMax.sent)


def test_upd_pick_report_prefers_latest_named_report():
    docs = [doc("Рапорт старый.pdf", "2026-11-20T10:00:00", "a"), doc("Рапорт новый.pdf", "2026-11-25T10:00:00", "b"), doc("Фото.jpg", "2026-11-26T10:00:00", "c")]
    assert ur.pick_report(docs)["attributes"]["download-link"] == "b"
    assert ur.pick_report([doc("Скан.pdf")])["attributes"]["download-link"] == "http://crm/f"      # единственный файл — берём
    assert ur.pick_report([doc("A.pdf", "2026-11-20T10:00:00", "a"), doc("B.pdf", "2026-11-21T10:00:00", "b")])["attributes"]["download-link"] == "b"   # имя не «рапорт» — берём свежий файл
    assert ur.pick_report([{"attributes": {"name": "рапорт", "download-link": None}}]) is None


# ───────────── подтверждение менеджеру в личку ─────────────

def connect_manager(env, mid=555):
    env.conn.executescript("""CREATE TABLE IF NOT EXISTS managers (vats_login TEXT, display_name TEXT, phone TEXT, active INTEGER DEFAULT 1, is_demo INTEGER DEFAULT 0, synergy_user TEXT);
        CREATE TABLE IF NOT EXISTS manager_max (max_user_id INTEGER PRIMARY KEY, vats_login TEXT NOT NULL, name TEXT, at TEXT NOT NULL);""")
    env.conn.execute("INSERT INTO managers VALUES ('bykov','Быков Иван','',1,0,'U1')")
    env.conn.execute("INSERT INTO manager_max VALUES (?,?,?,'now')", (mid, "bykov", "Быков Иван"))
    env.conn.commit()


def private(env):
    return [x for x in FakeMax.sent if x.get("user_id")]


@pytest.mark.parametrize("value,text", [(70000, "70 000 ₽"), (70000.5, "70 000,50 ₽"), (1234567.89, "1 234 567,89 ₽"), (0, "0 ₽"), (999, "999 ₽")])
def test_money_format(value, text):
    assert ir.money(value) == text


def test_manager_gets_confirmation_with_company_transport_and_sum(env):
    connect_manager(env)
    ir._handle_locked("D1", env.s, env.conn)
    msg, = private(env)
    assert msg["user_id"] == 555
    assert msg["text"] == "Заявка на оформление счёта для «ООО ТЕХНОСТРОЙ» за «Автокран 25 т» на сумму 36 000 ₽ отправлена."   # 4 ед × 9000


def test_confirmation_sum_is_quantity_times_rate(env):
    connect_manager(env)
    cu = env.crm.deal["attributes"]["customs"]; cu["custom-27801"] = 12.5; cu["custom-83"] = 1800
    ir._handle_locked("D1", env.s, env.conn)
    assert "на сумму 22 500 ₽" in private(env)[0]["text"]


@pytest.mark.parametrize("drop", ["custom-83"])
def test_confirmation_without_quantity_or_rate_says_sum_is_missing(env, drop):
    connect_manager(env)
    env.crm.deal["attributes"]["customs"].pop(drop)
    ir._handle_locked("D1", env.s, env.conn)
    assert "сумма не указана" in private(env)[0]["text"] and "на сумму" not in private(env)[0]["text"]


def test_no_confirmation_if_manager_has_not_connected_bot(env):
    ir._handle_locked("D1", env.s, env.conn)         # таблиц менеджеров нет вовсе
    assert private(env) == [] and len([x for x in FakeMax.sent if "text" in x and "user_id" not in x]) == 1
    assert rows(env) == [("sent", "invoice", None)], "запрос помощникам от этого не страдает"


def test_confirmation_failure_does_not_break_the_request(env, monkeypatch):
    connect_manager(env)
    class Broken(FakeMax):
        def send(self, **kw): raise RuntimeError("MAX 500")
    monkeypatch.setattr("app.invoice_max.Max", Broken)
    ir._handle_locked("D1", env.s, env.conn)
    assert rows(env) == [("sent", "invoice", None)]


def test_no_confirmation_when_group_message_failed_or_dry(env, monkeypatch):
    connect_manager(env)
    env.s.invoice_max_send = False
    ir._handle_locked("D1", env.s, env.conn)
    assert private(env) == []
    env.s.invoice_max_send = True
    monkeypatch.setattr(ir, "send_max", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("MAX 500")))
    env.conn.execute("DELETE FROM invoice_requests"); env.conn.commit()
    ir._handle_locked("D1", env.s, env.conn)
    assert private(env) == [], "если помощникам запрос не ушёл, менеджеру «отправлено» писать нельзя"


def test_no_confirmation_for_blocked_freight_request(env):
    connect_manager(env)
    env.crm.deal["attributes"]["customs"].update({"custom-30793": ["Трал"], "custom-30796": ["2"], "custom-30795": 9000})
    ir._handle_locked("D1", env.s, env.conn)
    assert private(env) == []


def test_repeated_press_does_not_spam_manager(env):
    connect_manager(env)
    ir._handle_locked("D1", env.s, env.conn); ir._handle_locked("D1", env.s, env.conn)
    assert len(private(env)) == 1


# ───────────── доставка входит в сумму ─────────────

def freight_deal(env, kind="Трал", trips="2", price=4500):
    cu = env.crm.deal["attributes"]["customs"]
    cu.update({"custom-30793": [kind], "custom-30796": [trips], "custom-30795": price})
    return env.crm.deal


def test_delivery_is_added_to_sum(env):
    d = freight_deal(env)                       # 4 ед × 9000 = 36 000 + 2 рейса × 4 500 = 9 000
    text = ir.confirm_text("ООО ТЕХНОСТРОЙ", ["Автокран 25 т"], ir.deal_sum(d), ir.delivery_sum(d))
    assert text == ("Заявка на оформление счёта для «ООО ТЕХНОСТРОЙ» за «Автокран 25 т» на сумму 45 000 ₽ "
                    "(техника 36 000 ₽ + доставка 9 000 ₽: рейсов 2 × 4 500 ₽) отправлена.")


@pytest.mark.parametrize("trips,price,total", [("1", 4500, "40 500 ₽"), ("4", 4500, "54 000 ₽"), ("3", 1234.5, "39 703,50 ₽")])
def test_delivery_sum_variants(env, trips, price, total):
    d = freight_deal(env, trips=trips, price=price)
    assert f"на сумму {total}" in ir.confirm_text("К", ["Т"], ir.deal_sum(d), ir.delivery_sum(d))


def test_no_delivery_means_plain_sum(env):
    d = env.crm.deal
    assert ir.delivery_sum(d) == (0, 0.0, 0.0, "")
    assert ir.confirm_text("К", ["Т"], ir.deal_sum(d), ir.delivery_sum(d)) == "Заявка на оформление счёта для «К» за «Т» на сумму 36 000 ₽ отправлена."


def test_delivery_chosen_but_incomplete_is_not_silently_dropped(env):
    d = env.crm.deal
    d["attributes"]["customs"].update({"custom-30793": ["Трал"], "custom-30796": ["2"]})       # цены рейса нет
    text = ir.confirm_text("К", ["Т"], ir.deal_sum(d), ir.delivery_sum(d))
    assert "на сумму 36 000 ₽" in text and "доставка в сумму не вошла: не указана цена рейса" in text


def test_delivery_without_main_sum_still_says_sum_missing(env):
    d = freight_deal(env)
    d["attributes"]["customs"].pop("custom-83")
    assert "сумма не указана" in ir.confirm_text("К", ["Т"], ir.deal_sum(d), ir.delivery_sum(d))


def test_manager_receives_sum_with_delivery_end_to_end(env, monkeypatch):
    connect_manager(env)
    freight_deal(env)
    env.s.invoice_freight_create = True
    monkeypatch.setattr("app.freight_deals.ensure_deals", lambda *a, **k: (["700001", "700002"], ""))
    monkeypatch.setattr("app.freight_deals.verify_created", lambda *a, **k: (True, []))
    ir._handle_locked("D1", env.s, env.conn)
    assert "на сумму 45 000 ₽ (техника 36 000 ₽ + доставка 9 000 ₽" in private(env)[0]["text"]


# ───────────── очистка полей после запроса (по одной сделке бывает несколько счетов) ─────────────

CLEARED = ("custom-27801", "custom-27802", "custom-30793", "custom-30796", "custom-30795")


def with_clear(env):
    env.s.invoice_clear_fields = True
    return env


def test_fields_are_cleared_after_successful_request(env):
    with_clear(env)
    freight_deal(env)
    env.s.invoice_freight_create = True
    import app.freight_deals as fd
    fd_orig = (fd.ensure_deals, fd.verify_created)
    fd.ensure_deals = lambda *a, **k: (["700001", "700002"], "")
    fd.verify_created = lambda *a, **k: (True, [])
    try:
        ir._handle_locked("D1", env.s, env.conn)
    finally:
        fd.ensure_deals, fd.verify_created = fd_orig
    cu = env.crm.deal["attributes"]["customs"]
    assert all(k not in cu for k in CLEARED), cu
    assert cu["custom-83"] == 9000, "«Ставка З» не очищается: это цена, она остаётся"
    assert len(FakeMax.sent) == 1 and "ИТОГО к счёту: 45 000 ₽" in FakeMax.sent[0]["text"], "помощникам ушли данные ДО очистки"


def test_second_invoice_for_the_same_deal_works(env):
    """Главное: после очистки менеджер вводит новые данные и запрашивает следующий счёт по той же сделке."""
    with_clear(env)
    ir._handle_locked("D1", env.s, env.conn)
    assert "ИТОГО к счёту: 36 000 ₽" in FakeMax.sent[0]["text"]
    old = (ir.datetime.now(ir.timezone.utc) - ir.timedelta(minutes=30)).isoformat()
    env.conn.execute("UPDATE invoice_requests SET created_at = ?", (old,)); env.conn.commit()
    cu = env.crm.deal["attributes"]["customs"]
    cu.update({"custom-27801": 5, "custom-27802": ["Смена"]})
    ir._handle_locked("D1", env.s, env.conn)
    assert "ИТОГО к счёту: 45 000 ₽" in FakeMax.sent[1]["text"] and len(FakeMax.sent) == 2      # 5 × 9000


def test_lists_that_refuse_null_are_cleared_with_empty_list(env):
    with_clear(env)
    env.crm.clear_mode = "lists_need_empty_list"
    cu = env.crm.deal["attributes"]["customs"]; cu["custom-30793"] = ["Трал"]
    left = ir.clear_request_fields(env.crm, "D1")
    assert left == [] and "custom-27802" not in env.crm.deal["attributes"]["customs"] and "custom-30793" not in env.crm.deal["attributes"]["customs"]


def test_clearing_failure_is_reported_not_silent(env):
    with_clear(env)
    env.crm.clear_mode = "never"
    ir._handle_locked("D1", env.s, env.conn)
    warn = [x["text"] for x in FakeMax.sent if "не очистились" in x.get("text", "")]
    assert len(warn) == 1 and "Кол-во ед" in warn[0] and "Очистите их вручную" in warn[0]
    assert rows(env) == [("sent", "invoice", None)], "запрос от этого не страдает"


def test_clearing_is_off_by_default(env):
    ir._handle_locked("D1", env.s, env.conn)
    assert env.crm.deal["attributes"]["customs"]["custom-27801"] == 4
    sums = [p for p in CRM.patches if "attributes" in p[1]["data"]]
    assert len(sums) == 1 and set(sums[0][1]["data"]["attributes"]["customs"]) == {"custom-30816"}, "пишем только «сумма счета», поля запроса не трогаем"
    assert [p[0] for p in CRM.patches if p not in sums] == ["deals/D1/relationships/status"], "и ставим статус «Счет выставлен» (09.12.2026)"


def test_nothing_cleared_if_request_did_not_reach_helpers(env, monkeypatch):
    with_clear(env)
    monkeypatch.setattr(ir, "send_max", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("MAX 500")))
    ir._handle_locked("D1", env.s, env.conn)
    assert env.crm.deal["attributes"]["customs"]["custom-27801"] == 4 and CRM.patches == [], "данные нужны для повторной попытки"
    env.s.invoice_max_send = False
    env.conn.execute("DELETE FROM invoice_requests"); env.conn.commit()
    ir._handle_locked("D1", env.s, env.conn)
    assert CRM.patches == [], "в сухом режиме CRM не трогаем"


def test_double_press_after_clearing_stays_silent(env):
    with_clear(env)
    ir._handle_locked("D1", env.s, env.conn)
    n = len(FakeMax.sent)
    ir._handle_locked("D1", env.s, env.conn)         # сразу второе нажатие: поля уже пустые
    assert len(FakeMax.sent) == n and rows(env) == [("sent", "invoice", None)]


def test_genuinely_empty_request_is_reported_to_group(env):
    with_clear(env)
    for k in CLEARED:
        env.crm.deal["attributes"]["customs"].pop(k, None)
    ir._handle_locked("D1", env.s, env.conn)
    assert len(FakeMax.sent) == 1 and "НЕ отправлен: не заполнено «Кол-во ед»" in FakeMax.sent[0]["text"]
    assert rows(env)[0][0] == "empty"


def test_delivery_only_request_is_not_empty(env):
    for k in ("custom-27801", "custom-27802"):
        env.crm.deal["attributes"]["customs"].pop(k, None)
    freight_deal(env)
    assert ir.request_is_empty(env.crm.deal) is False


def test_request_total_is_stored_for_invoice_check(env):
    with_clear(env)
    ir._handle_locked("D1", env.s, env.conn)
    assert env.conn.execute("SELECT total FROM invoice_requests").fetchone()[0] == 36000.0


def test_no_quantity_and_no_delivery_is_an_empty_request(env):
    env.crm.deal["attributes"]["customs"].pop("custom-27801")
    assert ir.request_is_empty(env.crm.deal) is True
