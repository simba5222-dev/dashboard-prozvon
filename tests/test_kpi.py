import json, sqlite3
from app import kpi


def _db():
    c = sqlite3.connect(":memory:"); c.row_factory = sqlite3.Row
    c.executescript("""
    create table calls(uid text, vats_login text, client_phone text, direction text, started_at text, local_date text,
      duration_sec int, is_demo int default 0);
    create table coach_calls(call_uid text, vats_login text, local_date text, result_json text);
    create table card_checks(call_uid text, need_filled int, objects_filled int);
    """)
    return c


def test_build_counts():
    c = _db()
    for i, (s, ph) in enumerate([(5, "1"), (60, "2"), (90, "3"), (30, "3")]):
        c.execute("insert into calls values(?,?,?,?,?,?,?,0)", (f"u{i}", "ткачевин", ph, "out", "", "2026-12-01", s))
    c.execute("insert into card_checks values('u1',1,0)"); c.execute("insert into card_checks values('u2',1,1)")
    c.execute("insert into coach_calls values('u1','ткачевин','2026-12-01',?)",
              (json.dumps({"relevant": True, "next_date": "2026-12-05", "outcome": "договорились", "skills": {"intro": 2}}),))
    c.execute("insert into coach_calls values('u2','ткачевин','2026-12-01',?)",
              (json.dumps({"relevant": True, "lost_chance": True, "outcome": "отказ", "skills": {"intro": 0, "price": None}}),))
    c.execute("insert into coach_calls values('u3','ткачевин','2026-12-01',?)", (json.dumps({"relevant": False}),))
    r = kpi.build(c, "ткачевин", "2026-12-01", "2026-12-01")
    t = r["total"]
    assert (t["out"], t["talk"], t["clients"], t["rated"]) == (4, 3, 2, 2)
    assert t["next_pct"] == 50 and t["lost_pct"] == 50 and t["done_pct"] == 50
    assert (t["cards"], t["need_pct"], t["objects_pct"]) == (2, 100, 50)
    assert {s["key"]: s["avg"] for s in r["skills"]}["intro"] == 1.0
    assert r["outcomes"]["отказ"] == 1


def test_empty_period():
    r = kpi.build(_db(), "ткачевин", "2026-12-01", "2026-12-02")
    assert r["total"]["out"] == 0 and r["total"]["talk_pct"] is None and r["rows"] == []


def test_twin_calls_counted_once_and_script():
    c = _db()
    c.execute("insert into calls values('LONGUID00001','ткачевин','79000000001','out','','2026-12-01',50,0)")
    c.execute("insert into calls values('123456','ткачевин','+79000000001','out','','2026-12-01',50,0)")   # двойник из Synergy
    c.execute("insert into coach_calls values('LONGUID00001','ткачевин','2026-12-01',?)",
              (json.dumps({"relevant": True, "script": {"past": 2, "price": 0, "objection": None}}),))
    c.execute("insert into coach_calls values('123456','ткачевин','2026-12-01',?)",
              (json.dumps({"relevant": True, "script": {"past": 0}}),))
    r = kpi.build(c, "ткачевин", "2026-12-01", "2026-12-01")
    assert r["total"]["out"] == 1 and r["total"]["rated"] == 1
    sc = {s["key"]: s["pct"] for s in r["script"]}
    assert sc["past"] == 100 and sc["price"] == 0 and sc["objection"] is None


def test_calls_list_matches_counts():
    c = _db()
    c.executescript("create table managers(vats_login text, display_name text);")
    for i, s in enumerate([60, 70, 5]):
        c.execute("insert into calls values(?,?,?,?,?,?,?,0)", (f"LONGUID0000{i}", "ткачевин", f"7900000000{i}", "out", "2026-12-01T10:00", "2026-12-01", s))
    c.execute("insert into coach_calls values('LONGUID00000','ткачевин','2026-12-01',?)",
              (json.dumps({"relevant": True, "lost_chance": True, "next_date": "", "script": {"next_day_time": 0}}),))
    c.execute("insert into coach_calls values('LONGUID00001','ткачевин','2026-12-01',?)",
              (json.dumps({"relevant": True, "next_date": "2026-12-05", "script": {"next_day_time": 2}}),))
    L = lambda m: [r["uid"] for r in kpi.calls_list(c, ["ткачевин"], "2026-12-01", "2026-12-01", m, 20)]
    b = kpi.build(c, "ткачевин", "2026-12-01", "2026-12-01", 20)["total"]
    assert len(L("out")) == b["out"] == 3 and len(L("talk")) == b["talk"] == 2
    assert L("lost") == ["LONGUID00000"] and len(L("lost")) == b["lost"]
    assert L("next") == ["LONGUID00001"] and L("bad_next_day_time") == ["LONGUID00000"] and L("ok_next_day_time") == ["LONGUID00001"]
    assert len(L("rated")) == b["rated"] == 2
