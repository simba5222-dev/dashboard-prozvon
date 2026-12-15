from app.upd_request import build_text, pick_report, ru_date


def doc(i, name, created="2026-11-25T10:00:00", link="http://x/f"):
    return {"id": i, "attributes": {"name": name, "created-at": created, "download-link": link}}


def test_pick_report():
    assert pick_report([]) is None
    assert pick_report([doc(1, "scan.pdf")])["id"] == 1                      # единственный файл — берём
    assert pick_report([doc(1, "договор.pdf", "2026-11-20"), doc(2, "scan.pdf", "2026-11-22")])["id"] == 2   # имя не «рапорт» — берём свежий файл
    docs = [doc(1, "Рапорт_1.pdf", "2026-11-20"), doc(2, "договор.pdf"), doc(3, "рапорт 2.pdf", "2026-11-24")]
    assert pick_report(docs)["id"] == 3                                       # свежий из рапортов


def test_text_and_period():
    deal = {"attributes": {"number": 66894, "description": "Адрес объекта: СПб, Стачек<br>Ц наша: 2750.0",
                           "customs": {"custom-11912": "2026-11-21T00:00:00.000+03:00",
                                       "custom-11913": "2026-11-23T00:00:00.000+03:00", "custom-11379": "8.0", "custom-83": 2750.0}}}
    t = build_text(deal, "1", client_name="АО П", inn="7805059786", transports=["МТЗ"], performer="ООО И ИНН : 1", managers=["А Б"])
    assert "Период работ: 21.11.2026 – 23.11.2026" in t and "Часы З: 8" in t and "Ц наша: 2750.0" in t
    assert ru_date("") == "" and ru_date("2026-11-21T00:00") == "21.11.2026"


def test_period_comes_from_monitoring_not_from_date_fields():
    cu = {"custom-11912": "2026-11-21T00:00:00.000+03:00", "custom-11913": "2026-11-23T00:00:00.000+03:00",
          "custom-478": "30.11.2026 / 9 / 9", "custom-479": "01.12.2026 / 9 / 9", "custom-484": "06.12.2026 / 4 / 4", "custom-485": ""}
    deal = {"attributes": {"number": 1, "description": "", "customs": {**cu, "custom-11379": "22", "custom-83": 1000.0}}}
    t = build_text(deal, "1", client_name="К", inn="1", transports=[], performer="И", managers=[])
    assert "Период работ: 30.11.2026 – 06.12.2026" in t and "21.11.2026" not in t


def test_period_one_day_and_fallback_when_monitoring_empty():
    deal = {"attributes": {"number": 1, "description": "", "customs": {"custom-478": "05.12.2026 / 8 / 8"}}}
    assert "Период работ: 05.12.2026\n" in build_text(deal, "1", client_name="К", inn="", transports=[], performer="", managers=[]) + "\n"
    deal = {"attributes": {"number": 1, "description": "", "customs": {"custom-11912": "2026-11-21T00:00:00.000+03:00", "custom-11913": "2026-11-23T00:00:00.000+03:00"}}}
    t = build_text(deal, "1", client_name="К", inn="", transports=[], performer="", managers=[])
    assert "21.11.2026 – 23.11.2026 (из полей сделки" in t
