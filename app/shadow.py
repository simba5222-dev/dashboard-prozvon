"""Теневой режим (DASH_SHADOW=1): экземпляр читает CRM и 1С, считает и показывает, но НИЧЕГО не пишет наружу.

Защита стоит на самом низком уровне — в сетевой библиотеке httpx: любой запрос POST/PATCH/PUT/DELETE (CRM Synergy, бот MAX, Telegram и т.д.)
блокируется и пишется в журнал. Так запись невозможна, даже если где-то в коде забыли проверку выключателя. Запись в свою базу SQLite не ограничивается.
Включается при импорте app.collector (его используют и страницы, и скрипты), поэтому действует и на таймеры."""
from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger("shadow")
BLOCKED = {"POST", "PATCH", "PUT", "DELETE"}


class ShadowWriteBlocked(RuntimeError):
    """Запись наружу запрещена теневым режимом."""


def enabled() -> bool:
    return os.environ.get("DASH_SHADOW", "").strip() == "1"


def _guard(request: httpx.Request) -> None:
    if request.method.upper() in BLOCKED:
        logger.warning("ТЕНЕВОЙ РЕЖИМ: заблокирован %s %s", request.method.upper(), str(request.url).split("?")[0])
        raise ShadowWriteBlocked(f"теневой режим: {request.method.upper()} {request.url.host} запрещён")


def activate() -> bool:
    """Ставит защиту (один раз). Возвращает True, если режим включён."""
    if not enabled():
        return False
    if getattr(httpx, "_shadow_on", False):
        return True
    sync_send, async_send = httpx.Client.send, httpx.AsyncClient.send

    def send(self, request, *a, **kw):
        _guard(request)
        return sync_send(self, request, *a, **kw)

    async def asend(self, request, *a, **kw):
        _guard(request)
        return await async_send(self, request, *a, **kw)
    httpx.Client.send, httpx.AsyncClient.send = send, asend
    httpx._shadow_on = True
    logger.warning("ТЕНЕВОЙ РЕЖИМ включён: запись в CRM, MAX и другие системы заблокирована")
    return True
