"""Роли запуска (app/roles.py): финансовая часть и звонки не должны пересекаться."""
import pytest
from fastapi import FastAPI

from app import roles

PATHS = ["/", "/report", "/orders", "/api/inbound-call", "/payments", "/payments/api/list", "/payments/api/1/allocate", "/uat-test",
         "/uat-test/api/state", "/api/synergy-invoice-request-hook/{secret}", "/api/synergy-upd-request-hook/{secret}",
         "/api/synergy-period-closed-hook/{secret}", "/api/synergy-deal-company-hook/{secret}", "/api/synergy-subor-hook/{secret}", "/health"]


def make():
    app = FastAPI()
    for p in PATHS:
        app.add_api_route(p, lambda: None, methods=["GET"])
    return app


def left(app):
    return {r.path for r in app.router.routes} & set(PATHS)


def test_finance_keeps_only_money_and_health():
    app = make()
    roles.apply_role(app, "finance")
    got = left(app)
    assert "/payments/api/list" in got and "/uat-test/api/state" in got and "/health" in got
    assert "/api/synergy-invoice-request-hook/{secret}" in got and "/api/synergy-period-closed-hook/{secret}" in got
    assert not got & {"/", "/report", "/orders", "/api/inbound-call", "/api/synergy-subor-hook/{secret}"}


def test_calls_has_none_of_the_money_routes():
    app = make()
    roles.apply_role(app, "calls")
    got = left(app)
    assert {"/", "/report", "/orders", "/api/inbound-call", "/api/synergy-subor-hook/{secret}", "/health"} <= got
    assert not any(p.startswith(("/payments", "/uat-test")) or "invoice" in p or "upd" in p or "period" in p or "deal-company" in p for p in got)


def test_all_changes_nothing_and_bad_role_is_rejected():
    app = make()
    assert roles.apply_role(app, "all") == 0 and left(app) == set(PATHS)
    with pytest.raises(ValueError):
        roles.apply_role(app, "finanse")


def test_background_parts_do_not_overlap():
    for part in ("finance", "calls"):
        assert roles.wants("all", part)
    assert roles.wants("finance", "finance") and not roles.wants("finance", "calls")
    assert roles.wants("calls", "calls") and not roles.wants("calls", "finance")


def test_login_and_auth_open_in_every_role():
    """Личный дашборд менеджера живёт на сервере звонков и входит через /_auth: при роли calls вход должен работать (500 у Кудрина 04.12.2026)."""
    from app import roles
    for path in ("/login", "/logout", "/_auth/kudrin"):
        assert not roles.is_finance_path(path)
        assert any(path.startswith(p) for p in roles.COMMON_PREFIXES)
