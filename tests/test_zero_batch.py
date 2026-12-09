"""Массовая запись нулей: берём только живые свежие сделки без «Суммы платежей»."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("zero_batch", Path(__file__).resolve().parents[1] / "scripts" / "zero_batch.py")
zb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zb)

NOW = datetime(2026, 12, 10, 1, 0, tzinfo=timezone(timedelta(hours=3)))


def deal(created="2026-12-01T10:00:00+03:00", paid=None, total=26000.0, name="738276", **extra):
    cu = {"custom-11983": total}
    if paid is not None:
        cu["custom-30778"] = paid
    return {"id": "1", "attributes": {"created-at": created, "name": name, "customs": cu, **extra}}


def test_live_fresh_deal_without_paid_is_candidate():
    for st in ("119", "15770", "120"):
        assert zb.is_candidate(deal(), st, NOW, 180)


def test_closed_trash_lost_stages_untouched():
    for st in ("173", "6523", "121", "16495", "12120", "12119", "11823"):
        assert not zb.is_candidate(deal(), st, NOW, 180), st


def test_old_deals_untouched():
    assert not zb.is_candidate(deal(created="2026-03-01T10:00:00+03:00"), "119", NOW, 180)


def test_filled_paid_zero_sum_archive_untouched():
    assert not zb.is_candidate(deal(paid=0.0), "119", NOW, 180), "поле уже заполнено (даже нулём)"
    assert not zb.is_candidate(deal(total=0.0), "119", NOW, 180), "суммы нет — остаток и так 0"
    assert not zb.is_candidate(deal(name="1С МСК стр. 4"), "119", NOW, 180)
    assert not zb.is_candidate(deal(**{"archived-at": "2026-12-05"}), "119", NOW, 180)
