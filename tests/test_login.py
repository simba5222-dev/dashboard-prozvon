"""Страница входа: пароли из htpasswd, долгая сессия-cookie, права по областям, защита от подбора и от подмены адреса возврата."""
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from passlib.hash import apr_md5_crypt

from app import login as lg


@pytest.fixture()
def env(tmp_path, monkeypatch):
    d = tmp_path / "auth"
    d.mkdir()
    (d / "htpasswd-payments").write_text(f"aleksandra:{apr_md5_crypt.hash('pw-pay')}\nkarta:{apr_md5_crypt.hash('pw-karta')}\n")
    (d / "htpasswd-uat").write_text(f"owner:{apr_md5_crypt.hash('pw-owner')}\nkarta:{apr_md5_crypt.hash('pw-karta')}\n")
    cfg = SimpleNamespace(auth_secret="s3cret-for-tests", auth_users_dir=str(d), auth_session_days=180)
    monkeypatch.setattr(lg, "_cfg", lambda: cfg)
    monkeypatch.setattr(lg.time, "sleep", lambda s: None)
    lg._fails.clear()
    app = FastAPI()
    app.include_router(lg.router)
    return TestClient(app, follow_redirects=False), cfg, d


def login(c, user, pw, nxt=""):
    return c.post("/login", data={"username": user, "password": pw, "next": nxt})


def test_page_renders_without_basic_auth_popup(env):
    c, *_ = env
    r = c.get("/login")
    assert r.status_code == 200 and "Вход в рабочий кабинет" in r.text and 'name="password"' in r.text and "WWW-Authenticate" not in r.headers


def test_login_ok_sets_long_session_and_redirects(env):
    c, cfg, _ = env
    r = login(c, "aleksandra", "pw-pay")
    assert r.status_code == 303 and r.headers["location"] == "/payments"
    sc = r.headers["set-cookie"]
    assert "fin_session=" in sc and "HttpOnly" in sc and "SameSite=lax" in sc and f"Max-Age={180 * 86400}" in sc
    assert c.get("/_auth/payments", cookies=c.cookies).status_code == 200
    assert login(c, "OWNER", "pw-owner").headers["location"] == "/uat-test"      # логин без учёта регистра


def test_wrong_password_and_unknown_user(env):
    c, *_ = env
    for u, p in (("aleksandra", "nope"), ("ghost", "x"), ("aleksandra", "")):
        r = login(c, u, p)
        assert r.status_code == 401 and "Неверный логин или пароль" in r.text and "set-cookie" not in r.headers


def test_realm_access(env):
    c, *_ = env
    login(c, "owner", "pw-owner")
    assert c.get("/_auth/uat-test".replace("uat-test", "uat")).status_code == 200
    assert c.get("/_auth/payments").status_code == 403           # вошёл, но платежи ему не положены
    c.cookies.clear()
    assert c.get("/_auth/payments").status_code == 401           # не вошёл
    login(c, "karta", "pw-karta")
    assert c.get("/_auth/payments").status_code == 200 and c.get("/_auth/uat").status_code == 200


def test_auth_user_header(env):
    c, *_ = env
    login(c, "aleksandra", "pw-pay")
    assert c.get("/_auth/payments").headers["x-auth-user"] == "aleksandra"


def test_password_change_logs_everyone_out(env):
    c, _, d = env
    login(c, "aleksandra", "pw-pay")
    assert c.get("/_auth/payments").status_code == 200
    (d / "htpasswd-payments").write_text(f"aleksandra:{apr_md5_crypt.hash('new-pw')}\nkarta:{apr_md5_crypt.hash('pw-karta')}\n")
    assert c.get("/_auth/payments").status_code == 401


def test_removed_from_realm_loses_access(env):
    c, _, d = env
    login(c, "karta", "pw-karta")
    (d / "htpasswd-uat").write_text(f"owner:{apr_md5_crypt.hash('pw-owner')}\n")
    assert c.get("/_auth/uat").status_code in (401, 403)         # набор доступов изменился — вход недействителен, нужен новый
    assert login(c, "karta", "pw-karta").status_code == 303 and c.get("/_auth/uat").status_code == 403 and c.get("/_auth/payments").status_code == 200


def test_tampered_and_expired_cookie(env):
    c, cfg, _ = env
    login(c, "aleksandra", "pw-pay")
    good = c.cookies.get("fin_session")
    body, sig = good.rsplit(".", 1)
    c.cookies.clear()                                          # дальше шлём только свои cookie, без сохранённой настоящей
    assert c.get("/_auth/payments", cookies={"fin_session": body + "." + "0" * 64}).status_code == 401
    assert c.get("/_auth/payments", cookies={"fin_session": body[:-2] + "xx." + sig}).status_code == 401
    old = lg.make_cookie("aleksandra", ["payments"], lg._fingerprint(lg.load_users()["aleksandra"]), now=time.time() - 181 * 86400)
    assert c.get("/_auth/payments", cookies={"fin_session": old}).status_code == 401
    cfg.auth_secret = "другой секрет"                         # сменили секрет — выходят все
    assert c.get("/_auth/payments", cookies={"fin_session": good}).status_code == 401


@pytest.mark.parametrize("nxt, want", [("//evil.example/x", "/payments"), ("https://evil.example", "/payments"), ("/\\evil", "/payments"), ("/admin", "/payments"),
                                       ("/uat-test", "/uat-test"), ("/payments?tab=wait", "/payments?tab=wait")])
def test_next_cannot_leave_site(env, nxt, want):
    c, *_ = env
    assert login(c, "karta", "pw-karta", nxt).headers["location"] == want


def test_bruteforce_lockout(env):
    c, *_ = env
    for _ in range(lg.FAIL_LIMIT):
        assert login(c, "aleksandra", "bad").status_code == 401
    r = login(c, "aleksandra", "pw-pay")                      # даже верный пароль в окне блокировки не проходит
    assert r.status_code == 429 and "Слишком много" in r.text
    assert login(c, "owner", "pw-owner").status_code == 429   # и с того же адреса под другим логином


def test_me_renews_old_session_and_logout(env):
    c, _, _ = env
    fp = lg._fingerprint(lg.load_users()["aleksandra"])
    old = lg.make_cookie("aleksandra", ["payments"], fp, now=time.time() - 3 * 86400)
    r = c.get("/login/me", cookies={"fin_session": old})
    c.cookies.clear()
    assert r.status_code == 200 and r.json()["user"] == "aleksandra" and "fin_session=" in r.headers["set-cookie"]   # срок отодвинут
    c.cookies.clear()
    fresh = lg.make_cookie("aleksandra", ["payments"], fp)
    assert "set-cookie" not in c.get("/login/me", cookies={"fin_session": fresh}).headers
    c.cookies.clear()
    assert c.get("/login/me").status_code == 401
    out = c.get("/logout")
    assert out.status_code == 303 and out.headers["location"] == "/login" and "Max-Age=0" in out.headers["set-cookie"]


def test_disabled_without_secret(env):
    c, cfg, _ = env
    cfg.auth_secret = ""
    assert login(c, "aleksandra", "pw-pay").status_code == 503
    assert c.get("/_auth/payments").status_code == 401


def test_kudrin_logs_in_under_dashboard_prefix_and_lands_on_own_page(env):
    """03.12.2026: личный вход менеджера за приставкой /dashboard, как страница входа платёжных дашбордов."""
    c, cfg, d = env
    (d / "htpasswd-kudrin").write_text(f"kudrin:{apr_md5_crypt.hash('pw-k')}\n")
    h = {"x-forwarded-prefix": "/dashboard"}
    page = c.get("/login", headers=h)
    assert 'action="/dashboard/login"' in page.text and "/dashboard/login/logo.png" in page.text
    own = "/dashboard/manager/%D0%BA%D1%83%D0%B4%D1%80%D0%B8%D0%BD"
    r = c.post("/login", data={"username": "kudrin", "password": "pw-k", "next": own}, headers=h)
    assert r.status_code == 303 and r.headers["location"] == own
    assert c.get("/_auth/kudrin").status_code == 200 and c.get("/_auth/payments").status_code == 403
    r2 = c.post("/login", data={"username": "kudrin", "password": "pw-k", "next": "/dashboard/payments"}, headers=h)
    assert r2.headers["location"].endswith("/manager/%D0%BA%D1%83%D0%B4%D1%80%D0%B8%D0%BD")     # чужой адрес возврата не принимается
    assert c.get("/logout", headers=h).headers["location"] == "/dashboard/login"
