"""Ежедневная отправка тренерских отчётов в MAX: что шлём, чего не шлём, повтор без дублей, сторож."""
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("coach_report_max", ROOT / "scripts" / "coach_report_max.py")
crm = importlib.util.module_from_spec(spec)
sys.modules["coach_report_max"] = crm
spec.loader.exec_module(crm)

DAY = "2026-12-01"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = tmp_path / "d.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE coach_reports (vats_login TEXT NOT NULL, local_date TEXT NOT NULL, text TEXT NOT NULL, stats_json TEXT, created_at TEXT NOT NULL, PRIMARY KEY (vats_login, local_date))")
    c.execute("CREATE TABLE calls (vats_login TEXT, local_date TEXT, duration_sec INTEGER)")
    c.commit()
    monkeypatch.setattr(crm, "DB", db)
    monkeypatch.setattr(crm, "MARK", tmp_path / "sent.json")
    sent, notes = [], []
    monkeypatch.setattr(crm, "send", lambda text: (sent.append(text), f"mid{len(sent)}")[1])
    monkeypatch.setattr(crm, "notify", lambda text: notes.append(text))

    def add(login, text, day=DAY):
        c.execute("INSERT OR REPLACE INTO coach_reports VALUES (?,?,?,?,?)", (login, day, text, "{}", "x"))
        c.commit()

    def call(login, dur=60, day=DAY):
        c.execute("INSERT INTO calls VALUES (?,?,?)", (login, day, dur))
        c.commit()
    env_call = call

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["coach_report_max.py", "--date", DAY, *args])
        return crm.main()
    add.call = call
    return add, run, sent, notes, tmp_path


def marks(tmp):
    f = tmp / "sent.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def test_dry_run_sends_nothing(env):
    add, run, sent, notes, tmp = env
    add("ткачевин", "Отчёт Ткачевин"); add("никитин", "Отчёт Никитин")
    assert run() == 0 and sent == [] and marks(tmp) == {}


def test_sends_both_reports_in_order_and_marks(env):
    add, run, sent, notes, tmp = env
    add("никитин", "Отчёт Никитин"); add("ткачевин", "Отчёт Ткачевин")
    assert run("--apply") == 0
    assert sent == ["Отчёт Ткачевин", "Отчёт Никитин"]                                   # порядок всегда один: сначала Ткачевин
    assert set(marks(tmp)[DAY]) == {"ткачевин", "никитин"}


def test_repeat_run_does_not_duplicate_and_force_resends(env):
    add, run, sent, notes, tmp = env
    add("ткачевин", "A"); add("никитин", "B")
    run("--apply"); run("--apply")
    assert sent == ["A", "B"]
    run("--apply", "--force")
    assert sent == ["A", "B", "A", "B"]


def test_weekend_no_reports_is_quiet_success(env):
    add, run, sent, notes, tmp = env
    assert run("--apply") == 0 and sent == [] and notes == []                            # выходной: ни сообщений, ни тревог
    assert run("--check") == 0 and notes == []


def test_only_one_manager_worked_sends_that_one_and_check_passes(env):
    add, run, sent, notes, tmp = env
    add("ткачевин", "Только Ткачевин")
    assert run("--apply") == 0 and sent == ["Только Ткачевин"]
    assert run("--check") == 0 and notes == []                                           # ждём только тех, у кого был отчёт


def test_check_alerts_when_reports_exist_but_not_sent(env):
    add, run, sent, notes, tmp = env
    add("ткачевин", "A"); add("никитин", "B")
    assert run("--check") == 1 and len(notes) == 1 and DAY in notes[0]
    run("--apply")
    notes.clear()
    assert run("--check") == 0 and notes == []


def test_check_alerts_when_only_part_was_sent(env):
    add, run, sent, notes, tmp = env
    add("ткачевин", "A"); add("никитин", "B")
    (tmp / "sent.json").write_text(json.dumps({DAY: {"ткачевин": ["m1"]}}), encoding="utf-8")
    assert run("--check") == 1 and len(notes) == 1


def test_send_failure_notifies_telegram_and_keeps_unsent_unmarked(env, monkeypatch):
    add, run, sent, notes, tmp = env
    add("ткачевин", "A"); add("никитин", "B")
    calls = []

    def flaky(text):
        calls.append(text)
        if len(calls) == 2:
            raise RuntimeError("MAX недоступен")
        return "mid"
    monkeypatch.setattr(crm, "send", flaky)
    with pytest.raises(RuntimeError):
        run("--apply")
    assert len(notes) == 1 and "не отправились" in notes[0]
    assert set(marks(tmp)[DAY]) == {"ткачевин"}                                          # первый ушёл и отмечен, второй — нет: повторный запуск дошлёт только его
    monkeypatch.setattr(crm, "send", lambda t: (sent.append(t), "m")[1])
    assert run("--apply") == 0 and sent == ["B"]


def test_chunks_respect_limit_and_keep_all_text():
    text = "\n".join(f"строка {i} " + "я" * 90 for i in range(200))
    parts = crm.chunks(text)
    assert all(len(p) <= crm.MAX_LEN for p in parts) and len(parts) > 1
    assert "\n".join(parts) == text                                                      # ничего не потеряли и не продублировали
    assert crm.chunks("короткий") == ["короткий"]
    huge = "x" * (crm.MAX_LEN * 2 + 10)
    assert "".join(crm.chunks(huge)) == huge and all(len(p) <= crm.MAX_LEN for p in crm.chunks(huge))


def test_check_alerts_when_calls_were_but_report_was_not_built(env):
    """Дыра, найденная 02.12: разбор упал на блокировке базы, отчётов нет, а сторож считал это «выходным»."""
    add, run, sent, notes, tmp = env
    add.call("ткачевин"); add.call("никитин", 90)
    assert run("--check") == 1 and len(notes) == 1 and "не собран" in notes[0] and "ткачевин" in notes[0] and "никитин" in notes[0]
    notes.clear()
    add("ткачевин", "A")                                                                    # собрали только одного
    assert run("--check") == 1 and "никитин" in notes[0] and "ткачевин" not in notes[0]


def test_short_calls_do_not_make_a_report_mandatory(env):
    add, run, sent, notes, tmp = env
    add.call("ткачевин", 8); add.call("никитин", 19)                                         # только короткие: отчёта не ждём
    assert run("--check") == 0 and notes == []


def test_kudrin_is_third_in_order_and_checked(env):
    """С 03.12.2026 отчёт ведётся и по Кудрину: уходит третьим, сторож ждёт его, если он говорил."""
    add, run, sent, notes, tmp = env
    add("кудрин", "Отчёт Кудрин"); add("никитин", "Отчёт Никитин"); add("ткачевин", "Отчёт Ткачевин")
    assert run("--apply") == 0 and sent == ["Отчёт Ткачевин", "Отчёт Никитин", "Отчёт Кудрин"]
    assert run("--check") == 0 and notes == []
    add.call("кудрин", 90, "2026-12-02")
    DAY2 = "2026-12-02"
    import sys as _s
    _s.argv = ["coach_report_max.py", "--date", DAY2, "--check"]
    assert crm.main() == 1 and "кудрин" in notes[0]                                         # звонки были, отчёта нет
