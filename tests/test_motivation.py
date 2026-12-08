from datetime import date

from app import motivation


def test_line_svg_curve_and_handles_none():
    svg = motivation.line_svg([1, None, 3, 2], ["01.12", "08.12", "15.12", "22.12"], "")
    assert svg.startswith("<svg") and "polyline" in svg and "22.12" in svg
    assert "stroke-dasharray" in svg  # идущий период — пунктир
    assert motivation.line_svg([None, None], ["a", "b"], "").startswith("<svg")


def test_periods_day_week_month():
    today = date(2026, 12, 9)  # среда
    for period, n in (("day", 14), ("week", 8), ("month", 6)):
        series, cur, prev, labels, title, vs = motivation._periods(today, period)
        assert len(series) == n == len(labels) and series[-1][1] == today and cur[1] == today
        assert prev[1] < cur[0] and title and vs
    _, cur, prev, *_ = motivation._periods(today, "week")
    assert cur == (date(2026, 12, 7), today) and prev == (date(2026, 11, 30), date(2026, 12, 2))
    _, cur, prev, *_ = motivation._periods(today, "month")
    assert cur == (date(2026, 12, 1), today) and prev == (date(2026, 11, 1), date(2026, 11, 9))
    # 31 марта: в феврале нет 31-го — граница сравнения не выходит за конец месяца
    _, _, prev, *_ = motivation._periods(date(2026, 3, 31), "month")
    assert prev == (date(2026, 2, 1), date(2026, 2, 28))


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
        for period, span in (("day", 1), ("week", 4), ("month", 3)):
            data = motivation.build(conn, login, date(2026, 12, 3), period)
            assert data["groups"] and data["span"] == span and data["title"]
