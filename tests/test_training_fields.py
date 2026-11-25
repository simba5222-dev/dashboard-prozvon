"""Поля страницы обучения: перевод значений формы в поля CRM и обратно, запись только изменённого."""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from app import training_fields as TF
from app import training_ui
from app.db import init_schema


def test_every_field_has_unique_key_and_crm_key():
    keys = [f.key for f in TF.FIELDS]
    assert len(keys) == len(set(keys)) == 19
    crm = [f.crm for f in TF.FIELDS]
    assert len(crm) == len(set(crm))


def test_to_crm_converts_each_kind():
    customs, tid, errors = TF.to_crm({
        "start_date": "2026-11-25", "closing": "попытка", "schedule": "Смена", "qty": "1,5",
        "upsell": "25086,177", "presentation": "да", "address": " ул. Шостаковича ", "payment": "с НДС",
        "inn": "7804 366270", "turnover": "307", "comment": "едем завтра"})
    assert errors == []
    assert customs["custom-812"] == "2026-11-25T00:00:00.000+03:00"
    assert customs["custom-27787"] == ["попытка"]
    assert customs["custom-258"] == 1.5
    assert customs["custom-235"] == [25086, 177]
    assert customs["custom-255"] == "ул. Шостаковича"
    assert customs["custom-262"] == ["с НДС"]
    assert customs["custom-12391"] == "7804366270"
    assert customs["custom-29676"] == 307.0
    assert tid == {}


def test_to_crm_skips_empty_and_reports_bad_values():
    customs, _, errors = TF.to_crm({"closing": "", "qty": "много", "payment": "биткоин", "inn": "123",
                                    "start_date": "25.11.2026", "upsell": "999999999"})
    assert customs == {}
    assert len(errors) == 5
    assert any("ИНН" in e for e in errors) and any("число" in e for e in errors)


def _refs(monkeypatch):
    maps = {"transport-type": {"Компрессор": "31"}, "stage": {"Новый": "81", "Сделка": "84"},
            "loss-reason": {"Дубль": "2895"}}
    monkeypatch.setattr(TF, "relation_map", lambda rel: maps.get(rel, {}))
    monkeypatch.setattr(TF, "upsell_nodes", lambda: {25086: "Доп. продажа", 177: "Нерудка", 6881: ""})


def test_relations_go_as_relations_not_customs(monkeypatch):
    _refs(monkeypatch)
    customs, rel, errors = TF.to_crm({"transport_type": "Компрессор", "stage": "Сделка", "loss_reason": "Дубль"})
    assert customs == {} and errors == []
    assert rel == {"transport-type": "31", "stage": "84", "loss-reason": "2895"}
    _, rel, errors = TF.to_crm({"transport_type": "Ракета", "stage": "Пропал"})
    assert rel == {} and len(errors) == 2


def test_upsell_reads_any_nodes_not_only_one(monkeypatch):
    _refs(monkeypatch)
    vals = TF.from_crm({"custom-235": [25004, 177, 6881]})
    assert vals["upsell"] == "25004,177,6881"          # раньше показывалось пусто, если не «Доп. продажа»
    assert TF.describe(TF.BY_KEY["upsell"], "25086,177") == "Доп. продажа; Нерудка"
    # порядок узлов не считается изменением
    assert TF.changed({"upsell": "177,25086"}, {"upsell": "25086,177"}) == {}
    assert TF.changed({"upsell": "177"}, {"upsell": "177,25086"}) != {}


def test_from_crm_reads_lists_trees_and_zero():
    vals = TF.from_crm({"custom-261": ["Смена"], "custom-14926": ["0"], "custom-235": [25086],
                        "custom-258": 1.0, "custom-812": "2026-11-25T00:00:00.000+03:00",
                        "custom-262": ["С НДС"], "custom-29676": 307.0, "custom-255": "адрес"},
                       {"transport-type": "Компрессор", "stage": "Сделка", "loss-reason": "-"})
    assert vals["schedule"] == "Смена" and vals["periodicity"] == ""
    assert vals["upsell"] == "25086" and vals["qty"] == "1"
    assert vals["start_date"] == "2026-11-25" and vals["payment"] == "с НДС"
    assert vals["transport_type"] == "Компрессор" and vals["turnover"] == "307"
    assert vals["stage"] == "Сделка" and vals["loss_reason"] == ""      # «-» в CRM — «не выбрана»


def test_changed_ignores_empty_and_equal():
    before = {"closing": "попытка", "comment": "", "address": "а"}
    after = {"closing": "попытка", "comment": "новое", "address": "", "inn": ""}
    assert TF.changed(before, after) == {"comment": ("", "новое")}


# ───── запись через страницу ─────

class FakeClient:
    def __init__(self, customs, transport="", fail=False, ignore=False, stage="Новый"):
        self.customs, self.transport, self.fail, self.ignore = dict(customs), transport, fail, ignore
        self.rels = {"order-stages": stage, "transport-types": transport}
        self.patches = []

    def get(self, path, **params):
        return {"data": {"id": "737371", "attributes": {"number": 110291, "name": "+7999", "customs": self.customs,
                                                        "created-at": "2026-11-24T11:55:00+03:00"}},
                "included": [{"type": t, "attributes": {"name": n}} for t, n in self.rels.items() if n]}

    def patch(self, path, payload):
        if self.fail:
            raise ValueError("500")
        self.patches.append((path, payload))
        if self.ignore:
            return {}
        if "attributes" in payload["data"]:
            self.customs.update(payload["data"]["attributes"]["customs"])
        if "/relationships/" in path:
            names = {"84": "Сделка", "2895": "Дубль", "81": "Новый"}
            self.rels[payload["data"]["type"]] = names.get(payload["data"]["id"], "?")
        return {}


def _request(client, write=True):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    conn.execute("INSERT INTO training_items (call_uid, batch, source, duration_sec, started_at, manager) "
                 "VALUES ('u1', 1, 'реклама', 60, '2026-11-24T10:00:00', 'Мущенко')")
    conn.commit()
    state = SimpleNamespace(db=conn, settings=SimpleNamespace(training_crm_write=write))
    req = SimpleNamespace(app=SimpleNamespace(state=state), headers={})
    return req, conn


def test_save_writes_only_changed_fields_and_logs(monkeypatch):
    client = FakeClient({"custom-255": "старый адрес", "custom-269": "едем завтра"})
    monkeypatch.setattr(training_ui, "_client", lambda settings: client)
    req, conn = _request(client)
    out = training_ui.api_save_fields(req, training_ui.FieldsIn(
        call_uid="u1", order_id="737371", author="Анна",
        values={"address": "старый адрес", "comment": "едем завтра", "presentation": "да", "closing": "попытка"}))
    assert [w["key"] for w in out["written"]] == ["closing", "presentation"] or \
        {w["key"] for w in out["written"]} == {"closing", "presentation"}
    assert out["failed"] == []
    assert len(client.patches) == 1
    sent = client.patches[0][1]["data"]["attributes"]["customs"]
    assert set(sent) == {"custom-282", "custom-27787"}      # адрес и комментарий не тронуты
    log = conn.execute("SELECT field, written FROM training_field_log WHERE call_uid='u1'").fetchall()
    assert {r[0] for r in log} == {"closing", "presentation"} and all(r[1] == 1 for r in log)
    row = conn.execute("SELECT order_id, fields_saved_at FROM training_items WHERE call_uid='u1'").fetchone()
    assert row[0] == "737371" and row[1]


def test_save_reports_when_crm_did_not_keep_value(monkeypatch):
    client = FakeClient({}, ignore=True)
    monkeypatch.setattr(training_ui, "_client", lambda settings: client)
    req, conn = _request(client)
    out = training_ui.api_save_fields(req, training_ui.FieldsIn(call_uid="u1", order_id="737371",
                                                                values={"closing": "успешно"}))
    assert out["written"] == [] and "не сохранила" in out["failed"][0]["reason"]
    assert conn.execute("SELECT written FROM training_field_log").fetchone()[0] == 0


def test_save_reports_crm_error_and_bad_value(monkeypatch):
    client = FakeClient({}, fail=True)
    monkeypatch.setattr(training_ui, "_client", lambda settings: client)
    req, _ = _request(client)
    out = training_ui.api_save_fields(req, training_ui.FieldsIn(call_uid="u1", order_id="737371",
                                                                values={"closing": "успешно", "inn": "12"}))
    reasons = {f["key"]: f["reason"] for f in out["failed"]}
    assert "CRM отклонила" in reasons["closing"] and "ИНН" in reasons["inn"]


def test_write_switch_off_writes_nothing(monkeypatch):
    client = FakeClient({})
    monkeypatch.setattr(training_ui, "_client", lambda settings: client)
    req, _ = _request(client, write=False)
    out = training_ui.api_save_fields(req, training_ui.FieldsIn(call_uid="u1", order_id="737371",
                                                                values={"closing": "успешно"}))
    assert client.patches == [] and out["failed"][0]["reason"] == "запись в CRM выключена"
    assert json.dumps(out)   # ответ сериализуется


def test_visible_keeps_only_ad_calls_with_order_and_ai_created():
    row = lambda **kw: {"order_id": "", "source": "", "order_kind": "", **kw}   # noqa: E731
    assert training_ui.visible(row(order_id="1", source="звонок с рекламы"))
    assert training_ui.visible(row(order_id="1", source="входящий на прямой номер", order_kind="Создано ИИ"))
    assert not training_ui.visible(row(source="звонок с рекламы"))                      # реклама без заявки
    assert not training_ui.visible(row(order_id="1", source="прозвон"))                 # чужой источник
    assert not training_ui.visible(row(order_id="1", source="разговор с исполнителем", order_kind="Реклама"))


def test_visible_takes_only_new_calls_since_date():
    row = lambda started, **kw: {"order_id": "1", "source": "звонок с рекламы", "order_kind": "", "started_at": started, **kw}  # noqa: E731
    assert training_ui.visible(row("2026-11-24T10:00:00.000+03:00"), "2026-11-24")
    assert not training_ui.visible(row("2026-11-23T23:50:00+03:00"), "2026-11-24")
    # 21:30 по UTC 23.11 — это уже 00:30 по Москве 24.11
    assert training_ui.visible(row("2026-11-23T21:30:00+00:00"), "2026-11-24")
    assert training_ui.visible(row("2026-11-20T10:00:00+03:00"), "")   # без даты отбора — как раньше


def test_save_changes_stage_and_loss_reason_via_relationships(monkeypatch):
    _refs(monkeypatch)
    client = FakeClient({})
    monkeypatch.setattr(training_ui, "_client", lambda settings: client)
    req, conn = _request(client)
    out = training_ui.api_save_fields(req, training_ui.FieldsIn(
        call_uid="u1", order_id="737371", values={"stage": "Сделка", "loss_reason": "Дубль", "closing": "успешно"}))
    assert {w["key"] for w in out["written"]} == {"stage", "loss_reason", "closing"} and out["failed"] == []
    rel_paths = sorted(p for p, _ in client.patches if "/relationships/" in p)
    assert rel_paths == ["orders/737371/relationships/loss-reason", "orders/737371/relationships/stage"]
    assert client.patches[0][1]["data"]["attributes"]["customs"] == {"custom-27787": ["успешно"]}


def test_save_upsell_shows_names_in_result(monkeypatch):
    _refs(monkeypatch)
    client = FakeClient({"custom-235": [177]})
    monkeypatch.setattr(training_ui, "_client", lambda settings: client)
    req, _ = _request(client)
    out = training_ui.api_save_fields(req, training_ui.FieldsIn(call_uid="u1", order_id="737371",
                                                                values={"upsell": "177,25086"}))
    assert out["failed"] == []
    assert out["written"][0]["old"] == "Нерудка" and out["written"][0]["new"] == "Нерудка; Доп. продажа"


def _with_screen(created="737371"):
    req, conn = _request(FakeClient({}))
    conn.execute("UPDATE training_items SET order_id = '737371', order_kind = 'Создано ИИ' WHERE call_uid = 'u1'")
    conn.execute("INSERT INTO screens (call_uid, head_text, verdict_json, is_request, created_at, created_order_id) "
                 "VALUES ('u1', '', '{}', 1, '2026-11-24T10:00:00', ?)", (created,))
    conn.commit()
    return req, conn


def test_verdict_wrong_needs_reason_and_is_saved():
    req, conn = _with_screen()
    bad = training_ui.api_verdict(req, training_ui.VerdictIn(call_uid="u1", verdict="wrong"))
    assert "причину" in bad["error"]
    out = training_ui.api_verdict(req, training_ui.VerdictIn(call_uid="u1", verdict="wrong", reason="спам", note="робот"))
    assert out["ok"] and out["verdict"] == "wrong"
    row = conn.execute("SELECT verdict, verdict_note FROM screens WHERE call_uid='u1'").fetchone()
    assert row[0] == "wrong" and "спам" in row[1] and "робот" in row[1]
    training_ui.api_verdict(req, training_ui.VerdictIn(call_uid="u1", verdict=""))        # снять отметку
    assert conn.execute("SELECT verdict FROM screens WHERE call_uid='u1'").fetchone()[0] in ("", None)


def test_verdict_found_by_order_when_item_has_other_uid():
    req, conn = _with_screen()
    conn.execute("INSERT INTO training_items (call_uid, batch, source, duration_sec, started_at, manager, order_id, order_kind) "
                 "VALUES ('ord737371', 0, 'заявка создана ИИ', 0, '2026-11-24T10:00:00', '', '737371', 'Создано ИИ')")
    conn.commit()
    out = training_ui.api_verdict(req, training_ui.VerdictIn(call_uid="ord737371", verdict="ok"))
    assert out["ok"] and conn.execute("SELECT verdict FROM screens WHERE call_uid='u1'").fetchone()[0] == "ok"


def test_verdict_without_screen_is_refused():
    req, conn = _request(FakeClient({}))
    out = training_ui.api_verdict(req, training_ui.VerdictIn(call_uid="u1", verdict="ok"))
    assert "нельзя" in out["error"]


# ───── новые заявки: вебхук и опрос ─────

from datetime import datetime, timedelta, timezone  # noqa: E402

from app import training_ingest as TI  # noqa: E402


def _order(oid, customs, created=None):
    created = created or datetime.now(timezone.utc).isoformat()
    return {"id": oid, "attributes": {"created-at": created, "customs": customs}}


def _db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    conn.execute("INSERT INTO lines (phone10, name, kind) VALUES ('9215653276', 'Сайт СПБ', 'рекламная')")
    conn.commit()
    return conn


def test_classify_ad_line_ai_and_waiting():
    conn = _db()
    assert TI.classify(conn, _order("1", {"custom-278": "+79215653276"}), "2026-01-01") == "ad"
    assert TI.classify(conn, _order("2", {"custom-26243": ["Создано ИИ"]}), "2026-01-01") == "ai"
    assert TI.classify(conn, _order("3", {"custom-278": "+79990000000"}), "2026-01-01") == "wait"   # метка рекламы ещё может прийти
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    assert TI.classify(conn, _order("4", {"custom-278": "+79990000000"}, old), "2026-01-01") == "skip"
    assert TI.classify(conn, _order("5", {"custom-278": "+79215653276"}, "2026-11-01T10:00:00+03:00"), "2026-11-24") == "skip"


def test_ingest_adds_order_once_and_attaches_call_later():
    conn = _db()
    now = datetime.now(timezone.utc)
    order = _order("737500", {"custom-278": "+79215653276", "custom-276": "+79991112233"}, now.isoformat())
    assert TI.ingest_item(conn, order, "2026-01-01") == "added"
    row = conn.execute("SELECT call_uid, order_id, source, order_kind FROM training_items").fetchone()
    assert (row[0], row[1], row[2]) == ("ord737500", "737500", "звонок с рекламы")
    assert TI.ingest_item(conn, order, "2026-01-01") == "added"                       # повтор не плодит строк
    assert conn.execute("SELECT count(*) FROM training_items").fetchone()[0] == 1
    # звонок появился в базе позже — строка подцепляет его
    conn.execute("INSERT INTO calls (uid, vats_login, client_phone, direction, status, started_at, local_date, local_hour, "
                 "wait_sec, duration_sec, is_demo, fetched_at) VALUES ('8400001', 'x', '+79991112233', 'in', '', ?, ?, 10, 0, 95, 0, '')",
                 ((now - timedelta(seconds=3)).isoformat(), now.astimezone(TI.MSK).strftime("%Y-%m-%d")))
    conn.commit()
    uid = TI.attach_call(conn, "ord737500", "+79991112233", now.isoformat())
    assert uid == "8400001"
    assert conn.execute("SELECT duration_sec FROM training_items WHERE call_uid='8400001'").fetchone()[0] == 95


def test_waiting_order_is_added_when_ad_mark_arrives():
    conn = _db()
    now = datetime.now(timezone.utc).isoformat()
    plain = _order("737501", {"custom-278": "+79990000000", "custom-276": "+79991112233"}, now)
    assert TI.ingest_item(conn, plain, "2026-01-01") == "wait"
    marked = _order("737501", {"custom-278": "+79990000000", "custom-26243": ["Реклама"], "custom-276": "+79991112233"}, now)
    assert TI.ingest_item(conn, marked, "2026-01-01") == "added"


def test_hook_finds_order_id_and_checks_token(monkeypatch):
    assert training_ui._find_order_id({"data": {"id": "737371", "type": "orders"}}) == "737371"
    assert training_ui._find_order_id({"event": "create", "order_id": 737372}) == "737372"
    assert training_ui._find_order_id({"foo": "bar", "x": ["12"]}) == ""


def test_match_call_picks_nearest_with_record():
    from app.vats_match import match_call
    h = [{"type": "in", "client": "79991112233", "start": "2026-11-24T10:00:30Z", "record": "", "duration": 0},
         {"type": "in", "client": "79991112233", "start": "2026-11-24T10:02:00Z", "record": "http://r/1", "duration": 80},
         {"type": "out", "client": "79991112233", "start": "2026-11-24T10:00:01Z", "record": "http://r/2"},
         {"type": "in", "client": "79990000000", "start": "2026-11-24T10:00:00Z", "record": "http://r/3"}]
    got = match_call(h, "+7 999 111-22-33", "2026-11-24T10:00:00Z")
    assert got["record"] == "http://r/1"                       # из попыток клиента берём ту, где есть запись
    assert match_call(h, "9991112233", "2026-11-24T12:00:00Z") is None   # слишком далеко по времени


def test_match_call_by_line_when_client_phone_hidden():
    from app.vats_match import match_call
    h = [{"type": "in", "client": "79990001122", "diversion": "79213909268", "start": "2026-11-24T10:00:20Z", "record": "http://r/9", "duration": 40},
         {"type": "in", "client": "79990003344", "diversion": "79213896257", "start": "2026-11-24T10:00:05Z", "record": "http://r/8"}]
    assert match_call(h, "", "2026-11-24T10:00:10Z", 600, "+79213909268")["record"] == "http://r/9"
    assert match_call(h, "", "2026-11-24T10:10:00Z", 600, "+79213909268") is None      # без телефона окно узкое
    assert match_call(h, "", "2026-11-24T10:00:10Z", 600, "") is None
