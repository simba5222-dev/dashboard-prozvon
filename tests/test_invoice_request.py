from app.invoice_request import build_text, field, plain, clean_name

DEAL = {"attributes": {"number": 66877, "description":
        "№заявки: Заявка-1<br>Начало работ: 23.11.2026<br>ИНН З: 7729702280<br>Адрес объекта: СПб, Фрунзенский<br>Ц наша: 3375.0<br>Выручка 2022: ",
        "customs": {"custom-83": "3375.0", "custom-27801": "8.0", "custom-27802": ["Час"], "custom-84": ["СК Техноресурс"]}}}


def test_format_matches_owner_template():
    t = build_text(DEAL, ["Олег Мущенко", "Анна П."], "3643670", "АО \"ГСТ\"", "", ["Экскаватор погрузчик"])
    assert t.splitlines() == [
        "🧾 Запрос счёта по сделке №66877", 'Клиент: АО "ГСТ" ИНН : 7729702280', "Выставить счёт от: СК Техноресурс", "Транспорт: Экскаватор погрузчик", "Начало работ: 23.11.2026",
        "Адрес объекта: СПб, Фрунзенский", "Ц наша: 3375.0", "Кол-во ед: 8", "Ед: Час", "Сумма за услугу: 27 000 ₽",
        "https://app.synergycrm.ru/deals/3643670", "Менеджер(ы): Олег Мущенко, Анна П.", "", "💰 ИТОГО к счёту: 27 000 ₽"]


def test_missing_parts_do_not_break():
    t = build_text({"attributes": {"description": ""}}, [], "1")
    assert "Менеджер(ы): не указан" in t and "Клиент: Клиент не указан" in t


def test_helpers():
    assert field(plain("A: 1<br>Б: 2"), "Б") == "2"
    assert clean_name("Экскаватор \xa0 -\xa0 -") == "Экскаватор"


def test_pick_company_by_inn_or_single():
    from app.invoice_request import pick_company
    a = {"id": "1", "attributes": {"inn": "7729702280"}}
    b = {"id": "2", "attributes": {"inn": "7805059786"}}
    assert pick_company([b, a], "7729702280")["id"] == "1"
    assert pick_company([b], "0000000000")["id"] == "2"      # одна компания — берём
    assert pick_company([a, b], "0000000000") is None         # несколько и ИНН не совпал — не угадываем


def test_transport_name_skips_dash_only_fields():
    from app.invoice_request import transport_name
    tr = {"attributes": {"brand": "МТЗ с щеткой \xa0 -\xa0 -", "customs": {"custom-30419": "- \xa0 -\xa0"}}}
    assert transport_name(tr) == "МТЗ с щеткой"
    only_type = {"attributes": {"brand": "", "customs": {"custom-30419": "-"}},
                 "relationships": {"transport-type": {"data": {"id": "35"}}}}
    assert transport_name(only_type, {"35": "МТЗ с щеткой"}) == "МТЗ с щеткой"



def _with(**cu):
    import copy
    d = copy.deepcopy(DEAL)
    d["attributes"].setdefault("customs", {}).update(cu)
    return d


def test_total_includes_delivery():
    """Сумма счёта = кол-во ед × Ставка З + рейсы × цена рейса (26.11.2026: в запросе общей суммы не было)."""
    d = _with(**{"custom-83": 3375.0, "custom-27801": 8, "custom-30793": ["Трал"], "custom-30796": ["2"], "custom-30795": 23000.0})
    lines = build_text(d, ["Олег Мущенко"], "3643670", "АО \"ГСТ\"", "", ["Экскаватор погрузчик"], ["", "🚚 Доставка (отдельно от основной услуги)"]).splitlines()
    assert "Сумма за услугу: 27 000 ₽" in lines
    assert lines[-2:] == ["💰 ИТОГО к счёту: 73 000 ₽", "   услуга 27 000 ₽ + доставка 46 000 ₽ (рейсов 2 × 23 000 ₽)"]


def test_total_warns_when_delivery_incomplete():
    d = _with(**{"custom-30793": ["Трал"], "custom-30796": ["2"]})
    lines = build_text(d, [], "1").splitlines()
    assert lines[-2:] == ["💰 ИТОГО к счёту: 27 000 ₽", "   ⚠️ доставка не учтена: не указана цена рейса"]


def test_total_when_sum_cannot_be_computed():
    t = build_text({"attributes": {"description": "", "customs": {}}}, [], "1")
    assert "Сумма счёта: не указана" in t and "ИТОГО" not in t


def test_org_missing_is_flagged():
    """Юр лицо З не заполнено — в запросе явное предупреждение, а не молчание (07.12.2026)."""
    t = build_text({"attributes": {"description": "", "customs": {}}}, [], "1")
    assert "⚠️ Выставить счёт от: Юр лицо З в сделке не указано" in t


class _Stub:
    def __init__(self, cards, deal_type):
        self.cards, self.deal_type = cards, deal_type

    def get(self, path, **kw):
        if path.endswith("/transports"):
            return {"data": self.cards, "included": []}
        return {"data": {"relationships": {"transport-type": {"data": {"type": "transport-types", "id": "80"}}}},
                "included": [{"type": "transport-types", "id": "80", "attributes": {"name": self.deal_type}}]}


def test_transport_falls_back_to_deal_type():
    """Карточек техники в сделке нет, тип транспорта указан на сделке — пишем его, а не «не указан» (сделка 67014)."""
    from app.invoice_request import deal_transports
    assert deal_transports(_Stub([], "Фронтальный погрузчик"), "1") == ["Фронтальный погрузчик"]


def test_transport_cards_win_over_deal_type():
    from app.invoice_request import deal_transports
    card = {"attributes": {"brand": "JCB 3CX"}, "relationships": {}}
    assert deal_transports(_Stub([card], "Фронтальный погрузчик"), "1") == ["JCB 3CX"]


def test_rate_warning_when_price_differs_from_rate():
    from app.invoice_request import rate_warning
    assert "3 000" in rate_warning("3250.0", 3000.0) and "3 250" in rate_warning("3250.0", 3000.0)
    assert rate_warning("3000.0", 3000.0) == "" and rate_warning("", 3000.0) == ""
