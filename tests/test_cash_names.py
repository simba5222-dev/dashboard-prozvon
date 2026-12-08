from app.cash_names import resolve

M = [
    {"display_name": "Быков Сергей Васильевич", "phone": "9313803554", "active": 1, "dept": "продажи"},
    {"display_name": "Егоров Игорь Валерьевич", "phone": "9219775163", "active": 1, "dept": "продажи"},
    {"display_name": "Ошурков Кирилл Владимирович", "phone": "9312492029", "active": 1, "dept": "продажи"},
    {"display_name": "Толстов Иван Александрович", "phone": "9312534671", "active": 1, "dept": "продажи"},
    {"display_name": "Сергеев Артем Алексеевич", "phone": "9312534671", "active": 0, "dept": "продажи"},
    {"display_name": "Воронков Евгений Вячеславович", "phone": "9210926799", "active": 1, "dept": "продажи"},
    {"display_name": "Мущенко Олег Викторович", "phone": "9210926799", "active": 1, "dept": "продажи"},
    {"display_name": "Дружинин Владислав Борисович", "phone": "9311012402", "active": 1, "dept": "продажи"},
]


def test_by_phone():
    assert resolve(M, "Серега Быков Техноресурс", "79313803554") == "Быков Сергей Васильевич"
    assert resolve(M, "Игорь Техноресурс", "79219775163") == "Егоров Игорь Валерьевич"


def test_inactive_duplicate_phone_ignored():
    assert resolve(M, "Ваня Менеджер Техноресурс", "79312534671") == "Толстов Иван Александрович"


def test_shared_phone_uses_first_name():
    assert resolve(M, "Женя Менеджер Техноресурс", "79210926799") == "Воронков Евгений Вячеславович"


def test_by_surname_without_phone_match():
    assert resolve(M, "Кирилл Ошурков", "79990000000") == "Ошурков Кирилл Владимирович"


def test_unique_first_name_when_phone_unknown():
    assert resolve(M, "Владислав Спецтехника", "79995161411") == "Дружинин Владислав Борисович"


def test_not_a_manager_stays_empty():
    assert resolve(M, "Никита Техноресурс", "79312259979") == ""
    assert resolve(M, "Дарья Техноресурс Помошник", "79213892380") == ""
