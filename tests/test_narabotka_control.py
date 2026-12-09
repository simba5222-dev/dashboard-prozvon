"""Контроль наработки: часы нужны за каждый день периода, а не только за вчера (решение владельца 10.12.2026)."""
from datetime import date

from app import narabotka_control as nc

TODAY = date(2026, 12, 12)


def deal(start, end=None, entries=(), stage=nc.STAGE_WORK, **extra):
    cu = {"custom-11912": f"{start}T00:00:00.000+03:00"}
    if end:
        cu["custom-11913"] = f"{end}T00:00:00.000+03:00"
    for i, d in enumerate(entries):
        cu[f"custom-{478 + i}"] = f"{d} / 8 / 8"
    return {"id": "1", "attributes": {"number": 100, "name": "n", "customs": cu, **extra}}


def gap(**kw):
    stage = kw.pop("stage", nc.STAGE_WORK)
    return nc.gap_for(deal(**kw), stage, TODAY)


def test_first_day_not_entered_next_morning():
    g = gap(start="2026-12-11")
    assert g and g.missing == [date(2026, 12, 11)] and g.overdue == [], "первый день: срок «на следующий день» ещё не прошёл"


def test_entered_yesterday_no_gap():
    assert gap(start="2026-12-11", entries=["11.12.2026"]) is None


def test_work_not_started_no_gap():
    assert gap(start="2026-12-12") is None and gap(start="2026-12-20") is None, "сегодняшний день вносят завтра"


def test_multi_day_every_day_required_and_gap_in_the_middle():
    g = gap(start="2026-12-08", entries=["08.12.2026", "09.12.2026", "11.12.2026"])
    assert g.missing == [date(2026, 12, 10)] and g.overdue == [date(2026, 12, 10)], "пропуск посреди периода — просрочка"


def test_end_date_limits_required_days():
    g = gap(start="2026-12-08", end="2026-12-09", entries=["08.12.2026"])
    assert g.missing == [date(2026, 12, 9)], "после «Окончания работ» часы не требуются"
    assert gap(start="2026-12-08", end="2026-12-09", entries=["08.12.2026", "09.12.2026"]) is None


def test_zero_hours_entry_counts_as_entered():
    d = deal(start="2026-12-11")
    d["attributes"]["customs"]["custom-478"] = "11.12.2026 / 0 / 0"
    assert nc.gap_for(d, nc.STAGE_WORK, TODAY) is None


def test_other_stages_ignored():
    assert gap(start="2026-12-08", stage="119") is None
    assert gap(start="2026-12-08", stage="173") is None


def test_archived_or_finished_ignored():
    assert gap(start="2026-12-08", **{"archived-at": "2026-12-10"}) is None


def test_long_period_capped_by_slots():
    d = nc.required_days(date(2026, 10, 1), None, TODAY)
    assert len(d) == nc.MAX_PERIOD_DAYS


def test_weekends_optional():
    assert nc.required_days(date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15), weekends=False) == [date(2026, 12, 11), date(2026, 12, 14)]
