"""Страница входа вместо серого окна браузера (01.12.2026) для «финансов» на офисном сервере.

Как работает:
  * nginx на каждый запрос к /payments и /uat-test спрашивает `/_auth/{realm}` (auth_request); нет действующей сессии — отправляет на /login;
  * логин и пароль проверяются по тем же файлам htpasswd, что и раньше (`data/auth/htpasswd-payments`, `htpasswd-uat`), пароли остаются прежними;
  * сессия — подписанная cookie `fin_session` (HMAC-SHA256, секрет DASH_AUTH_SECRET), HttpOnly, Secure, SameSite=Lax. Живёт `auth_session_days` суток (по умолчанию
    180) и продлевается при каждом открытии страницы: браузер «запоминает» человека, пока он сам не очистит cookie;
  * cookie привязана к паролю (отпечаток хэша): сменили пароль в htpasswd — все старые входы сразу недействительны; сменили секрет — выходят все;
  * защита от подбора: 6 неудач за 10 минут по логину или по адресу — блокировка на время окна, плюс пауза на каждую неудачу;
  * доступ по адресу (только офис) остаётся в nginx и действует поверх входа.
Имя пользователя в приложение по-прежнему передаёт только nginx заголовком X-Remote-User (из X-Auth-User ответа этой проверки): подделать его снаружи нельзя.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape
from passlib.hash import apr_md5_crypt

from app.config import get_settings

logger = logging.getLogger(__name__)
router = APIRouter()
COOKIE = "fin_session"
REALMS = {"payments": "htpasswd-payments", "uat": "htpasswd-uat", "kudrin": "htpasswd-kudrin"}
HOME = {"payments": "/payments", "uat": "/uat-test", "kudrin": "/manager/кудрин"}
SAFE_PREFIXES = ("/payments", "/uat-test", "/manager/кудрин")
PREFIX_REALM = {"/payments": "payments", "/uat-test": "uat", "/manager/кудрин": "kudrin"}      # куда какой области можно возвращать после входа
FAIL_LIMIT, FAIL_WINDOW = 6, 600
_fails: dict[str, deque] = defaultdict(deque)
_env = Environment(loader=FileSystemLoader(str(Path(__file__).parent / "templates")), autoescape=select_autoescape(["html"]))
LOGO = Path(__file__).parent / "login_assets" / "logo.png"


def _prefix(request: Request) -> str:
    """Приставка адреса за обратным прокси (в Амстердаме страницы живут под /dashboard)."""
    return request.headers.get("x-forwarded-prefix", "").rstrip("/")


def _cfg() -> Any:
    return get_settings()


def _users_dir() -> Path:
    p = Path(_cfg().auth_users_dir)
    return p if p.is_absolute() else Path(__file__).resolve().parents[1] / p


def load_users() -> dict[str, dict[str, str]]:
    """{логин: {область: хэш}} из файлов htpasswd (формат Apache, как у nginx)."""
    out: dict[str, dict[str, str]] = {}
    for realm, fname in REALMS.items():
        f = _users_dir() / fname
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if ":" in line and not line.startswith("#"):
                user, h = line.split(":", 1)
                out.setdefault(user.strip(), {})[realm] = h.strip()
    return out


def _fingerprint(hashes: dict[str, str]) -> str:
    return hashlib.sha256("|".join(f"{k}={v}" for k, v in sorted(hashes.items())).encode()).hexdigest()[:12]


def _sign(body: str) -> str:
    return hmac.new(_cfg().auth_secret.encode(), body.encode(), hashlib.sha256).hexdigest()


def make_cookie(user: str, realms: list[str], fp: str, now: float | None = None) -> str:
    now = int(now or time.time())
    payload = {"u": user, "r": sorted(realms), "f": fp, "iat": now, "exp": now + int(_cfg().auth_session_days) * 86400}
    body = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    return f"{body}.{_sign(body)}"


def read_cookie(value: str | None, now: float | None = None) -> dict | None:
    """Действующая сессия или None: подпись, срок и отпечаток пароля (сменили пароль — вход недействителен)."""
    if not value or "." not in value or not _cfg().auth_secret:
        return None
    body, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(body)):
        return None
    try:
        p = json.loads(base64.urlsafe_b64decode(body.encode()))
    except ValueError:
        return None
    if int(p.get("exp", 0)) < (now or time.time()):
        return None
    hashes = load_users().get(p.get("u", ""))
    if not hashes or _fingerprint(hashes) != p.get("f"):
        return None
    p["r"] = [r for r in p.get("r", []) if r in hashes]     # права берём из файлов: убрали человека из области — доступ пропал
    return p if p["r"] else None


def _set_cookie(resp: Response, request: Request, value: str) -> None:
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(COOKIE, value, max_age=int(_cfg().auth_session_days) * 86400, httponly=True, secure=secure, samesite="lax", path="/")


def _client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


def _blocked(keys: list[str], now: float | None = None) -> bool:
    now = now or time.time()
    for k in keys:
        q = _fails[k]
        while q and q[0] < now - FAIL_WINDOW:
            q.popleft()
        if len(q) >= FAIL_LIMIT:
            return True
    return False


def safe_next(nxt: str | None, realms: list[str], host: str = "", prefix: str = "") -> str:
    if prefix and nxt and nxt.startswith(prefix + "/"):
        nxt = unquote(nxt[len(prefix):])
        return prefix + safe_next(nxt, realms, host)
    if nxt:
        nxt = unquote(nxt)
    if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt and any((nxt == p or nxt.startswith(p + "/") or nxt.startswith(p + "?")) and PREFIX_REALM[p] in realms for p in SAFE_PREFIXES):
        return nxt
    if host.startswith("zp.") and "uat" in realms:
        return HOME["uat"]
    if "payments" in realms:
        return HOME["payments"]
    return HOME["uat"] if "uat" in realms else HOME[realms[0]]


def _page(request: Request, status: int = 200, error: str = "", nxt: str = "", user: str = "") -> HTMLResponse:
    html = _env.get_template("login.html").render(error=error, next=nxt, user=user, disabled=not _cfg().auth_secret, base=_prefix(request))
    return HTMLResponse(html, status_code=status, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def _go(request: Request, path: str) -> RedirectResponse:
    """Переход после входа. Приставку добавляем, если путь её ещё не содержит; кириллицу кодируем."""
    pre = _prefix(request)
    if pre and not path.startswith(pre + "/"):
        path = pre + path
    return RedirectResponse(quote(path, safe="/?=&%"), status_code=303)


@router.get("/login")
def login_form(request: Request, nxt: str = Query("", alias="next"), denied: str = ""):
    sess = read_cookie(request.cookies.get(COOKIE))
    if sess and not denied:
        return _go(request, safe_next(nxt, sess["r"], request.headers.get("host", ""), _prefix(request)))
    return _page(request, error="У этой учётной записи нет доступа к странице. Войдите под другим логином." if denied else "", nxt=nxt, user=sess["u"] if sess else "")


@router.post("/login")
def login_submit(request: Request, username: str = Form(""), password: str = Form(""), nxt: str = Form("", alias="next")):
    user = username.strip().lower()
    keys = [f"u:{user}", f"ip:{_client_ip(request)}"]
    if not _cfg().auth_secret:
        return _page(request, 503, "Вход временно не настроен. Сообщите администратору.", nxt)
    if _blocked(keys):
        return _page(request, 429, "Слишком много неудачных попыток. Подождите несколько минут и попробуйте снова.", nxt)
    hashes = next((h for u, h in load_users().items() if u.lower() == user), None)
    ok = False
    if hashes and password:
        for h in hashes.values():
            try:
                ok = apr_md5_crypt.verify(password, h) or ok
            except ValueError:
                continue
    if not ok:
        now = time.time()
        for k in keys:
            _fails[k].append(now)
        time.sleep(0.6)
        logger.warning("вход: неудача, логин %r, адрес %s", user, _client_ip(request))
        return _page(request, 401, "Неверный логин или пароль.", nxt)
    real = next(u for u in load_users() if u.lower() == user)
    for k in keys:
        _fails.pop(k, None)
    resp = _go(request, safe_next(nxt, list(hashes), request.headers.get("host", ""), _prefix(request)))
    _set_cookie(resp, request, make_cookie(real, list(hashes), _fingerprint(hashes)))
    logger.info("вход: %s, адрес %s", real, _client_ip(request))
    return resp


@router.api_route("/logout", methods=["GET", "POST"])
def logout(request: Request):
    resp = RedirectResponse(_prefix(request) + "/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


@router.get("/_auth/{realm}")
def auth_check(request: Request, realm: str):
    """Для nginx auth_request: 200 + X-Auth-User — пускать; 401 — нет входа; 403 — вошёл, но в эту область нельзя."""
    sess = read_cookie(request.cookies.get(COOKIE))
    if not sess:
        return Response(status_code=401)
    if realm not in sess["r"]:
        return Response(status_code=403)
    return Response(status_code=200, headers={"X-Auth-User": sess["u"]})


@router.get("/login/me")
def whoami(request: Request):
    """Кто вошёл (для значка «имя · Выйти» на страницах) + продление сессии: каждое открытие страницы отодвигает срок на полный период."""
    sess = read_cookie(request.cookies.get(COOKIE))
    if not sess:
        return JSONResponse({"user": None}, status_code=401, headers={"Cache-Control": "no-store"})
    resp = JSONResponse({"user": sess["u"], "realms": sess["r"]}, headers={"Cache-Control": "no-store"})
    if time.time() - int(sess.get("iat", 0)) > 86400:       # не чаще раза в сутки
        hashes = load_users().get(sess["u"], {})
        _set_cookie(resp, request, make_cookie(sess["u"], list(hashes), _fingerprint(hashes)))
    return resp


@router.get("/login/logo.png")
def logo():
    return FileResponse(LOGO, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
