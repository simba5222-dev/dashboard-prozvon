"""Сторож базы: сообщает один раз на неполадку и один раз на восстановление; одиночный сбой записи не тревожит."""
import importlib.util
import sqlite3
from pathlib import Path

spec = importlib.util.spec_from_file_location("db_watch", Path(__file__).resolve().parents[1] / "scripts" / "db_watch.py")
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def test_normal_is_silent():
    st, msgs = w.evaluate({}, 3.0, True)
    assert msgs == [] and st["alerted"] is False


def test_big_wal_alerts_once_then_recovers():
    st, msgs = w.evaluate({}, 4400.0, True)
    assert len(msgs) == 1 and "4400" in msgs[0]
    st, msgs = w.evaluate(st, 4400.0, True)
    assert msgs == []                       # повторно не шумим
    st, msgs = w.evaluate(st, 2.0, True)
    assert len(msgs) == 1 and "в норме" in msgs[0]
    st, msgs = w.evaluate(st, 2.0, True)
    assert msgs == []


def test_single_lock_failure_is_ignored_two_alert():
    st, msgs = w.evaluate({}, 1.0, False)
    assert msgs == [] and st["lock_fails"] == 1
    st, msgs = w.evaluate(st, 1.0, False)
    assert len(msgs) == 1 and "блокировк" in msgs[0]
    st, msgs = w.evaluate(st, 1.0, True)
    assert st["lock_fails"] == 0 and "в норме" in msgs[0]


def test_probe_write_detects_held_lock(tmp_path):
    db = tmp_path / "t.db"
    a = sqlite3.connect(str(db))
    a.execute("CREATE TABLE x (i INT)")
    a.commit()
    assert w.probe_write(db, timeout=1.0) is True
    a.execute("BEGIN IMMEDIATE")            # кто-то держит запись
    assert w.probe_write(db, timeout=0.5) is False
    a.rollback()
    assert w.probe_write(db, timeout=1.0) is True


def test_stale_payments_sync_alerts():
    st, msgs = w.evaluate({}, 1.0, True, sync_min=600.0)
    assert len(msgs) == 1 and "не обновлялся" in msgs[0]
    st, msgs = w.evaluate(st, 1.0, True, sync_min=0.3)
    assert len(msgs) == 1 and "в норме" in msgs[0]
    assert w.evaluate({}, 1.0, True, sync_min=None)[1] == []
