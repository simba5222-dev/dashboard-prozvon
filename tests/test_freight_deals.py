import sqlite3

from app.freight_deals import child_payload, delivery_block, ensure_deals, freight_plan, verify_created

PARENT = {"attributes": {"number": 66894, "customs": {
    "custom-30793": ["Эвакуатор"], "custom-30796": ["2"], "custom-30795": 12000.0, "custom-77": "СПб, Стачек 47",
    "custom-11914": ["БН с НДС"], "custom-16356": "7805059786"}},
    "relationships": {"company": {"data": {"id": "2000"}}, "responsible": {"data": {"id": "8271"}},
                      "contact": {"data": None}, "source": {"data": {"id": "2474"}}}}


class Fake:
    def __init__(self, fail_on=None):
        self.posts, self.fail_on, self.n = [], fail_on, 0

    def post(self, path, body):
        if path == "deals":
            self.n += 1
            if self.fail_on == self.n:
                raise RuntimeError("таймаут")
            self.posts.append(body)
            return {"data": {"id": str(900 + self.n), "attributes": {"number": 70000 + self.n}}}
        return {}

    def get(self, path, **kw):
        return {"data": []}


def test_plan():
    assert freight_plan({}) == (0, None, "", "")
    assert freight_plan({"custom-30793": ["Да"]}) == (0, None, "", "")        # старое значение — не перевозка
    assert freight_plan(PARENT["attributes"]["customs"]) == (2, 12000.0, "Эвакуатор", "")
    assert freight_plan({"custom-30793": ["Трал"], "custom-30795": 1000})[3] == "не указано количество рейсов"
    assert freight_plan({"custom-30793": ["Трал"], "custom-30796": ["1"]})[3] == "не указана цена рейса"


def test_payload_copies_what_owner_asked():
    b = child_payload(PARENT, "1", 1, 2, 12000.0, "Эвакуатор", "http://d/1", "2000", None, "8271", "2474")["data"]
    cu = b["attributes"]["customs"]
    assert cu["custom-83"] == 12000.0 and cu["custom-27801"] == 1 and cu["custom-27802"] == ["Рейс"]
    assert cu["custom-77"] == "СПб, Стачек 47" and cu["custom-16356"] == "7805059786" and "рейс 1 из 2" in cu["custom-26751"]
    assert b["relationships"]["transport-type"]["data"]["id"] == "83"      # «Эвакуатор», выбор менеджера and "contact" not in b["relationships"]
    assert "custom-30793" not in cu           # в новой сделке перевозки нет: цикла не будет


def test_creates_per_trip_once():
    conn, fk = sqlite3.connect(":memory:"), Fake()
    made, note = ensure_deals(conn, fk, PARENT, "1", "http://d/1", create=True)
    assert made == ["70001", "70002"] and note == "" and len(fk.posts) == 2
    made2, _ = ensure_deals(conn, fk, PARENT, "1", "http://d/1", create=True)   # повторное нажатие кнопки
    assert made2 == ["70001", "70002"] and len(fk.posts) == 2


def test_dry_mode_writes_nothing_and_failure_is_not_retried():
    conn = sqlite3.connect(":memory:")
    fk = Fake()
    made, note = ensure_deals(conn, fk, PARENT, "1", "u", create=False)
    assert made == [] and "сухой" in note and not fk.posts
    fk2 = Fake(fail_on=1)
    made, note = ensure_deals(conn, fk2, PARENT, "1", "u", create=True)
    assert made == ["70002"] and "рейс 1" in note
    made, note = ensure_deals(conn, fk2, PARENT, "1", "u", create=True)    # неопределённый сбой вслепую не повторяем
    assert len(fk2.posts) == 1 and "неопределённо" in note
    conn.execute("UPDATE freight_deals SET error = 'Client error 422' WHERE trip_no = 1")   # отказ 4xx — можно повторить
    made, note = ensure_deals(conn, fk2, PARENT, "1", "u", create=True)
    assert "70003" in made and len(fk2.posts) == 2


class FakeRead(Fake):
    def __init__(self, type_id="83", price=12000.0):
        super().__init__()
        self.type_id, self.price = type_id, price

    def get(self, path, **kw):
        if path.startswith("deals/9"):
            return {"data": {"attributes": {"customs": {"custom-83": self.price}},
                             "relationships": {"transport-type": {"data": {"id": self.type_id}}}}}
        return {"data": []}


def test_verify_created_and_delivery_block():
    conn = sqlite3.connect(":memory:")
    fk = FakeRead()
    made, _ = ensure_deals(conn, fk, PARENT, "1", "u", create=True)
    ok, problems = verify_created(conn, fk, PARENT, "1")
    assert ok and not problems
    assert verify_created(conn, FakeRead(type_id="77"), PARENT, "1")[0] is False        # тип транспорта не тот
    assert verify_created(conn, FakeRead(price=1.0), PARENT, "1")[0] is False           # цена не та
    blk = delivery_block(PARENT, made)
    assert "Чем везем: Эвакуатор" in blk and "Кол-во рейсов: 2" in blk and "Цена рейса: 12000" in blk
    assert blk[-1] == "Сделки на перевозку: №70001, №70002"
    assert verify_created(sqlite3.connect(":memory:"), fk, PARENT, "1")[0] is False     # ничего не создавали


class FakeDiscard(FakeRead):
    discarded: set = set()

    def get(self, path, **kw):
        if path.startswith("deals/9"):
            did = path.split("/")[1]
            attrs = {"customs": {"custom-83": self.price}}
            if did in self.discarded:
                attrs["discarded-at"] = "2026-11-25T18:32:35"
            return {"data": {"attributes": attrs, "relationships": {"transport-type": {"data": {"id": self.type_id}}}}}
        return {"data": []}


def test_discarded_child_is_recreated_and_fails_verification():
    conn = sqlite3.connect(":memory:")
    fk = FakeDiscard()
    ensure_deals(conn, fk, PARENT, "1", "u", create=True)
    assert len(fk.posts) == 2
    fk.discarded = {"901"}                      # рейс 1 отбросили в CRM
    assert verify_created(conn, fk, PARENT, "1")[0] is False
    made, _ = ensure_deals(conn, fk, PARENT, "1", "u", create=True)
    assert len(fk.posts) == 3 and "70003" in made and "70002" in made   # пересоздан только отброшенный рейс
