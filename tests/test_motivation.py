from datetime import date

from app import motivation


def test_bar_svg_marks_last_and_handles_none():
    svg = motivation.bar_svg([1, None, 3], ["01.12", "08.12", "15.12"], "")
    assert svg.startswith("<svg") and "var(--accent)" in svg and "15.12" in svg


def test_value_ratio_and_avg():
    assert motivation._value("ratio:a:b", {"a": 1, "b": 4}) == 0.25
    assert motivation._value("ratio:a:b", {"a": 1}) is None
    assert motivation._value("avg:sk", {"sk_sum": 3, "sk_n": 2}) == 1.5


def test_agg_range():
    D = {date(2026, 12, 1): {"out": 5}, date(2026, 12, 2): {"out": 7}, date(2026, 12, 9): {"out": 100}}
    assert motivation._agg(D, date(2026, 12, 1), date(2026, 12, 4))["out"] == 12


def test_build_runs_on_real_schema(tmp_path):
    from app.db import connect, init_schema
    conn = connect(str(tmp_path / "t.db"))
    init_schema(conn)
    conn.execute("INSERT INTO managers(vats_login, display_name, dept, active) VALUES ('ткачевин','Ткачевин Михаил','прозвон',1)")
    for login, _ in motivation.MANAGERS:
        data = motivation.build(conn, login, date(2026, 12, 3))
        assert data["groups"] and data["span"] == 4
