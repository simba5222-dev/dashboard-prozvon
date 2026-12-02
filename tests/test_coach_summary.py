"""Сводка дня для тренерского отчёта: не молчит, когда ответ модели обрезан (01.12.2026 отчёт Ткачевина ушёл без разбора)."""
import pytest

from app import coach

ROWS = [{"a": {"summary": "Разговор", "outcome": "ok", "good": [], "bad": []}, "when": "10:00", "dur": 60, "phone": "+79990000000"}]
STATS = {"all": 99, "talk": 52, "relevant": 52, "minutes": 79, "skill_avg": {}}


@pytest.fixture()
def calls(monkeypatch):
    seen = []

    def fake(answers):
        it = iter(answers)

        def ask(static, dynamic, **kw):
            seen.append(kw)
            return next(it)
        monkeypatch.setattr(coach, "спросить_claude_с_кэшем", ask)
        return seen
    return fake


def test_first_try_ok_uses_8000_tokens_and_long_timeout(calls):
    seen = calls([{"report": "Разбор дня"}])
    assert coach.day_summary(ROWS, STATS, "прозвон", api_key="k", model="m") == "Разбор дня"
    assert len(seen) == 1 and seen[0]["max_tokens"] == 8000 and seen[0]["timeout_sec"] >= 240        # было 4000 токенов и 60 секунд


def test_truncated_answer_is_retried_with_bigger_limit(calls):
    seen = calls([None, {"report": "Разбор дня после повтора"}])                                       # обрезанный ответ не разобрался → None
    assert coach.day_summary(ROWS, STATS, "прозвон", api_key="k", model="m") == "Разбор дня после повтора"
    assert [k["max_tokens"] for k in seen] == [8000, 16000]


def test_empty_report_field_counts_as_failure_too(calls):
    seen = calls([{"report": "   "}, {"report": "Есть"}])
    assert coach.day_summary(ROWS, STATS, "прозвон", api_key="k", model="m") == "Есть" and len(seen) == 2


def test_still_empty_raises_instead_of_sending_a_hollow_report(calls):
    calls([None, {"other": 1}])
    with pytest.raises(RuntimeError, match="не вернул сводку"):
        coach.day_summary(ROWS, STATS, "прозвон", api_key="k", model="m")
