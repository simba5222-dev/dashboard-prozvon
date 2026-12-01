"""Запись результата разбора звонка переживает занятую базу (на «database is locked» вчера потерялся отчёт)."""
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("coach_report_mod", ROOT / "scripts" / "coach_report.py")
cr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cr)


class FlakyConn:
    def __init__(self, fail_times, message="database is locked"):
        self.fail, self.message, self.executed, self.commits = fail_times, message, 0, 0

    def execute(self, sql, args):
        self.executed += 1
        if self.fail > 0:
            self.fail -= 1
            raise sqlite3.OperationalError(self.message)

    def commit(self):
        self.commits += 1


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)


def test_retries_until_the_database_is_free():
    c = FlakyConn(3)
    cr.save_with_retry(c, "INSERT", ())
    assert c.executed == 4 and c.commits == 1                                  # три отказа, четвёртая попытка записала


def test_gives_up_after_all_tries_and_reports_the_error():
    c = FlakyConn(100)
    with pytest.raises(sqlite3.OperationalError):
        cr.save_with_retry(c, "INSERT", (), tries=5)
    assert c.executed == 5 and c.commits == 0


def test_other_errors_fail_immediately_without_retry():
    c = FlakyConn(1, message="no such table: coach_calls")
    with pytest.raises(sqlite3.OperationalError):
        cr.save_with_retry(c, "INSERT", ())
    assert c.executed == 1


def test_writes_for_real_in_a_temp_database(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE t (a, b)")
    cr.save_with_retry(conn, "INSERT INTO t VALUES (?,?)", (1, "x"))
    assert conn.execute("SELECT * FROM t").fetchall() == [(1, "x")]
