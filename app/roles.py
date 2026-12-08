"""Роли запуска одного и того же кода (30.11.2026, подготовка переноса «финансов» на офисный сервер).

    DASH_ROLE=all      — всё, как работало до переноса (Амстердам, пока не перенесли);
    DASH_ROLE=finance  — только платежи, счета, УАТ-Тест и вебхуки CRM по счетам/УПД/закрытию периода (офисный сервер);
    DASH_ROLE=calls    — всё остальное: звонки, заявки, разбор моделью (Амстердам после переноса).

Лишние ручки не отдаются вообще (404), а фоновые потоки второй роли не запускаются, поэтому оба сервера не делают одну и ту же работу
дважды (это важно: «слушать» бота MAX и писать в CRM должен только один из них)."""
from __future__ import annotations

ROLES = ("all", "finance", "calls")
FINANCE_PREFIXES = ("/payments", "/uat-test", "/api/synergy-invoice-request-hook", "/api/synergy-upd-request-hook",
                    "/api/synergy-period-closed-hook", "/api/synergy-deal-company-hook")
# Вход (страница, выход, проверка для nginx) нужен на обоих серверах: личный дашборд менеджера (Кудрин) живёт в Амстердаме
# и входит через /_auth/kudrin. 04.12.2026 при роли calls они были закрыты и дашборд Кудрина отвечал 500.
COMMON_PREFIXES = ("/health", "/static", "/docs", "/openapi.json", "/redoc", "/login", "/logout", "/_auth")


def is_finance_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") or path.startswith(p) for p in FINANCE_PREFIXES)


def wants(role: str, part: str) -> bool:
    """Нужно ли запускать фоновую часть: part = «finance» (бот MAX, платёжные циклы) или «calls» (обучение, звонки)."""
    return role == "all" or role == part


def apply_role(app, role: str) -> int:
    """Убирает из приложения ручки чужой роли. Возвращает, сколько убрано."""
    if role not in ROLES:
        raise ValueError(f"DASH_ROLE должен быть одним из {ROLES}, а не {role!r}")
    if role == "all":
        return 0
    keep, dropped = [], 0
    for r in app.router.routes:
        path = getattr(r, "path", "") or ""
        common = any(path == p or path.startswith(p) for p in COMMON_PREFIXES)
        mine = is_finance_path(path)
        if common or (mine if role == "finance" else not mine):
            keep.append(r)
        else:
            dropped += 1
    app.router.routes[:] = keep
    return dropped
