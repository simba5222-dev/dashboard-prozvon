"""Личная страница менеджера (вход Кудрина, 03.12.2026): без ссылок на остальной дашборд и на разбор звонков."""
from types import SimpleNamespace

from app import main


def render(manager_view: bool) -> str:
    calls = [dict(uid="u1", started_at="2026-12-03T10:00:00", client_phone="+7 900 000-00-00", duration_sec=90, has_transcript=True, orders_count=1, deals_count=0)]
    return main.TEMPLATES.env.get_template("manager.html").render(
        request=SimpleNamespace(url=SimpleNamespace(path="/manager/кудрин"), query_params={}), base="/dashboard", version="t", settings=None, demo=False, sources_ready=True, manager_view=manager_view,
        day="2026-12-03", manager={"display_name": "Кудрин Иван Михайлович"}, vats_login="кудрин", calls=calls, card_fields=[], threshold=20)


def test_personal_view_hides_other_pages_and_call_details():
    html = render(True)
    assert "Кудрин Иван Михайлович" in html and "+7 900 000-00-00" in html          # свои звонки видит
    for forbidden in ("/call/", "/report", "ко всем менеджерам", "messenger-sends"):
        assert forbidden not in html


def test_owner_view_keeps_links():
    html = render(False)
    assert "/dashboard/call/u1" in html and "ко всем менеджерам" in html
