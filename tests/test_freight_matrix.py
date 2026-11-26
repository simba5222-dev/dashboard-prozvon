"""Сделки на перевозку: все варианты полей, повторы, сбои, одновременные нажатия (проверка 26.11.2026)."""
import itertools
import sqlite3
import threading
import time

import httpx
import pytest

from app import freight_deals as fd


def http_error(code):
    req = httpx.Request("POST", "http://f")
    return httpx.HTTPStatusError(f"Client error '{code}' for url", request=req, response=httpx.Response(code, request=req)) if code < 500 \
        else httpx.HTTPStatusError(f"Server error '{code}' for url", request=req, response=httpx.Response(code, request=req))


class FakeCRM:
    def __init__(self):
        self.deals, self.posts, self.fail_on, self.delay = {}, [], None, 0.0
        self._n = itertools.count(5000)
        self.lock = threading.Lock()

    def post(self, path, body):
        if path.startswith("deals/") and path.endswith("/performers"):
            return {}
        assert path == "deals"
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.posts.append(body)
            if self.fail_on and self.fail_on(len(self.posts)):
                raise self.fail_on.exc
            i = str(next(self._n))
            self.deals[i] = {"attributes": {"number": 700000 + int(i), "customs": dict(body["data"]["attributes"]["customs"])},
                             "relationships": {"transport-type": {"data": body["data"]["relationships"]["transport-type"]["data"]}}}
            return {"data": {"id": i, "attributes": {"number": 700000 + int(i)}}}

    def get(self, path, **kw):
        parts = path.split("/")
        if len(parts) == 3 and parts[2] == "performers":
            return {"data": []}
        d = self.deals.get(parts[1])
        if d is None:
            raise httpx.HTTPStatusError("404 Not Found", request=httpx.Request("GET", "http://f"), response=httpx.Response(404))
        return {"data": {"id": parts[1], **d}}


def parent(kind="Трал", trips="2", price=9000.0, **extra):
    cu = {"custom-30793": [kind] if kind else None, "custom-30796": [trips] if trips else None, "custom-30795": price,
          "custom-77": "Москва, Тверская 1", "custom-11914": ["Безнал"], "custom-16356": "7804548657"}
    cu.update(extra)
    return {"attributes": {"number": 66894, "customs": cu},
            "relationships": {"company": {"data": {"id": "C1"}}, "contact": {"data": None}, "responsible": {"data": {"id": "U1"}},
                              "source": {"data": None}}}


@pytest.fixture()
def conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "f.db"), timeout=30, check_same_thread=False)
    c.executescript(fd.SCHEMA)
    return c


@pytest.mark.parametrize("kind,trips,price,want", [
    ("Трал", "1", 9000.0, (1, 9000.0, "Трал", "")),
    ("Эвакуатор", "4", 5000, (4, 5000.0, "Эвакуатор", "")),
    ("Трал", " 3 ", 9000, (3, 9000.0, "Трал", "")),
    ("Трал", "0", 9000, (0, None, "Трал", "некорректное количество рейсов или цена рейса")),
    ("Трал", "5", 9000, (0, None, "Трал", "некорректное количество рейсов или цена рейса")),
    ("Трал", "2", 0, (0, None, "Трал", "некорректное количество рейсов или цена рейса")),
    ("Трал", "2", -100, (0, None, "Трал", "некорректное количество рейсов или цена рейса")),
    ("Трал", "два", 9000, (0, None, "Трал", "не указано количество рейсов")),
    ("Трал", "2", None, (0, None, "Трал", "не указана цена рейса")),
    ("Трал", None, 9000, (0, None, "Трал", "не указано количество рейсов")),
    ("Автовышка", "2", 9000, (0, None, "", "")),            # «чем везем?» не из списка — перевозки нет
    (None, "2", 9000, (0, None, "", "")),
])
def test_freight_plan_matrix(kind, trips, price, want):
    assert fd.freight_plan(parent(kind, trips, price)["attributes"]["customs"]) == want


@pytest.mark.parametrize("price", ["5 000", "5000,50", "9000 руб"])
def test_price_written_as_text_is_refused_not_guessed(price):
    """Цена строкой с пробелом/запятой: не угадываем и не создаём сделку с неверной ставкой."""
    n, p, k, why = fd.freight_plan(parent(price=price)["attributes"]["customs"])
    assert n == 0 and why


def test_creates_each_trip_once_and_is_idempotent(conn):
    crm = FakeCRM()
    made, note = fd.ensure_deals(conn, crm, parent(trips="3"), "P1", "http://deal", create=True)
    assert len(made) == 3 and note == "" and len(crm.posts) == 3
    again, note = fd.ensure_deals(conn, crm, parent(trips="3"), "P1", "http://deal", create=True)
    assert again == made and len(crm.posts) == 3, "повторное нажатие не должно создавать сделки"
    ok, problems = fd.verify_created(conn, crm, parent(trips="3"), "P1")
    assert ok, problems


def test_child_payload_carries_client_price_address_and_unit(conn):
    crm = FakeCRM()
    fd.ensure_deals(conn, crm, parent(trips="1", price=12500.0), "P1", "http://deal/P1", create=True)
    b = crm.posts[0]["data"]
    cu = b["attributes"]["customs"]
    assert cu["custom-83"] == 12500.0 and cu["custom-27801"] == 1 and cu["custom-27802"] == ["Рейс"]
    assert cu["custom-77"] == "Москва, Тверская 1" and cu["custom-16356"] == "7804548657" and "http://deal/P1" in cu["custom-26751"]
    assert b["relationships"]["transport-type"]["data"]["id"] == "77" and b["relationships"]["company"]["data"]["id"] == "C1"
    assert "contact" not in b["relationships"] and "source" not in b["relationships"]


def test_second_trip_failure_keeps_first_and_blocks_blind_retry(conn):
    crm = FakeCRM()
    crm.fail_on = lambda n: n == 2
    crm.fail_on.exc = http_error(503)
    made, note = fd.ensure_deals(conn, crm, parent(trips="2"), "P1", "u", create=True)
    assert len(made) == 1 and "рейс 2" in note
    crm.fail_on = None
    made2, note2 = fd.ensure_deals(conn, crm, parent(trips="2"), "P1", "u", create=True)
    assert len(made2) == 1 and "неопределённо" in note2 and len(crm.posts) == 2, "после 5xx вслепую не повторяем"
    ok, problems = fd.verify_created(conn, crm, parent(trips="2"), "P1")
    assert not ok and any("рейс 2" in x for x in problems)


def test_client_error_is_retried_safely(conn):
    crm = FakeCRM()
    crm.fail_on = lambda n: n == 1
    crm.fail_on.exc = http_error(422)
    made, note = fd.ensure_deals(conn, crm, parent(trips="1"), "P1", "u", create=True)
    assert made == [] and note
    crm.fail_on = None
    made2, note2 = fd.ensure_deals(conn, crm, parent(trips="1"), "P1", "u", create=True)
    assert len(made2) == 1 and note2 == ""


def test_discarded_child_is_recreated(conn):
    crm = FakeCRM()
    made, _ = fd.ensure_deals(conn, crm, parent(trips="1"), "P1", "u", create=True)
    cid = next(iter(crm.deals))
    crm.deals[cid]["attributes"]["discarded-at"] = "2026-11-26T10:00:00"
    made2, _ = fd.ensure_deals(conn, crm, parent(trips="1"), "P1", "u", create=True)
    assert len(crm.posts) == 2 and made2 != made


def test_dry_mode_creates_nothing(conn):
    crm = FakeCRM()
    made, note = fd.ensure_deals(conn, crm, parent(trips="2"), "P1", "u", create=False)
    assert made == [] and not crm.posts and "сухой режим" in note


def test_price_changed_after_creation_is_caught_by_verification(conn):
    crm = FakeCRM()
    fd.ensure_deals(conn, crm, parent(trips="1", price=9000.0), "P1", "u", create=True)
    ok, problems = fd.verify_created(conn, crm, parent(trips="1", price=9500.0), "P1")
    assert not ok and any("Ставка З" in x for x in problems)


def test_wrong_transport_type_is_caught(conn):
    crm = FakeCRM()
    fd.ensure_deals(conn, crm, parent(kind="Трал", trips="1"), "P1", "u", create=True)
    ok, problems = fd.verify_created(conn, crm, parent(kind="Эвакуатор", trips="1"), "P1")
    assert not ok and any("тип транспорта" in x for x in problems)


def test_simultaneous_button_presses_create_each_trip_once(tmp_path):
    """Два вебхука одной сделки одновременно (CRM иногда зовёт дважды): сделок на перевозку ровно столько, сколько рейсов."""
    db = str(tmp_path / "race.db")
    sqlite3.connect(db).executescript(fd.SCHEMA)
    crm = FakeCRM()
    crm.delay = 0.05
    out = []

    def press():
        c = sqlite3.connect(db, timeout=30, check_same_thread=False)
        out.append(fd.ensure_deals(c, crm, parent(trips="3"), "P1", "u", create=True))
    ts = [threading.Thread(target=press) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(crm.posts) == 3, f"создано сделок на перевозку: {len(crm.posts)} вместо 3"


def test_second_invoice_on_same_deal_gets_its_own_freight_deals(conn):
    """По одной сделке несколько счетов: рейсы первого счёта уходят в архив, второй счёт создаёт свои сделки."""
    crm = FakeCRM()
    made1, _ = fd.ensure_deals(conn, crm, parent(trips="2", price=9000.0), "P1", "u", create=True)
    assert len(made1) == 2
    assert fd.archive(conn, "P1", 25) == 2
    made2, note = fd.ensure_deals(conn, crm, parent(trips="1", price=4000.0), "P1", "u", create=True)
    assert len(made2) == 1 and note == "" and len(crm.posts) == 3 and made2[0] not in made1
    ok, problems = fd.verify_created(conn, crm, parent(trips="1", price=4000.0), "P1")
    assert ok, problems
    # архив не мешает идемпотентности нового счёта
    fd.ensure_deals(conn, crm, parent(trips="1", price=4000.0), "P1", "u", create=True)
    assert len(crm.posts) == 3


def test_without_archive_old_freight_would_be_reused_and_blocked(conn):
    """Зачем нужен архив: без него второй счёт принял бы старые рейсы за свои и упёрся в несовпадение цены."""
    crm = FakeCRM()
    fd.ensure_deals(conn, crm, parent(trips="1", price=9000.0), "P1", "u", create=True)
    fd.ensure_deals(conn, crm, parent(trips="1", price=4000.0), "P1", "u", create=True)
    assert len(crm.posts) == 1
    ok, problems = fd.verify_created(conn, crm, parent(trips="1", price=4000.0), "P1")
    assert not ok and any("Ставка З" in x for x in problems)
