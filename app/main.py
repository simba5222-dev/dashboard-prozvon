"""Дашборд прозвона: экраны и служебные ручки.

Доступ закрыт basic-авторизацией на уровне nginx — дашборд показывает работу
конкретных людей. Отдельных учёток внутри приложения пока нет: когда менеджерам
понадобится видеть свою статистику, это надо будет делать по-настоящему, а не
раздачей общего пароля.
"""

from __future__ import annotations

import re
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app import __version__
from app.config import Settings, get_settings
from app.db import (
    CARD_FIELDS, approve_screen, connect, dismiss_inbound, has_any_data, init_schema,
    judge_screen, save_ad_verdict, save_order_comment, save_training_correction,
    training_rows,
)
from fastapi.responses import FileResponse, RedirectResponse

from app.stats import _parsed_analysis as parsed_analysis  # noqa: E402
from app.transport_report import added_cards as transport_added_cards  # noqa: E402
from app.stats import (
    search_added,
    search_day, search_feed, search_tasks, search_by_type, heard_checks, heard_summary,
    heard_problems, search_cold_suppliers,
    sales_search_rows, sales_search_by_order, sales_search_by_manager,
    ai_transport_rows, link_comparison,
    call_detail,
    calls_of_day,
    day_summary,
    inbound_rows,
    inbound_totals,
    local_now,
    managers,
    order_detail,
    caught_rows,
    trial_rows,
    orders_of_period,
    period_summary,
    report_rows,
    report_totals,
    digest_rows,
    coaching_picks,
    messenger_sends_by_day,
    messenger_sends_overview,
)

logger = logging.getLogger(__name__)
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
from app import shadow as _shadow   # noqa: E402
_shadow.register(TEMPLATES)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    conn = connect(settings.db_path)
    init_schema(conn)
    app.state.settings = settings
    app.state.db = conn

    if settings.demo_mode and not has_any_data(conn):
        from app.demo import seed

        n = seed(conn, offset_hours=settings.timezone_offset_hours)
        logger.warning("демо-режим: создано %s показательных звонков", n)

    if not settings.vats_configured:
        logger.warning("ВАТС не настроена: звонки собирать неоткуда")
    if not settings.synergy_configured:
        logger.warning("Synergy не настроена: карточки проверять нечем")
    from app.roles import wants
    if wants(settings.role, "calls") and settings.synergy_configured and settings.training_poll_sec > 0:
        import threading

        from app import training_ingest
        from app.training_ui import _client as _training_client

        threading.Thread(target=training_ingest.loop, args=(settings, _training_client, connect),
                         name="training-poll", daemon=True).start()
    if wants(settings.role, "finance") and settings.synergy_configured and settings.invoice_max_send and settings.max_token and settings.invoice_chat_id:
        import threading

        from app import invoice_max
        from app.training_ui import _client as _invoice_client

        threading.Thread(target=invoice_max.loop, args=(settings, _invoice_client, connect),
                         name="invoice-max", daemon=True).start()
    logger.info("дашборд запущен")
    yield
    conn.close()


app = FastAPI(title="Дашборд прозвона", version=__version__, lifespan=lifespan)

from app.payments_ui import router as payments_router  # noqa: E402  страница «Финансы → Платежи» (разнос платежей по сделкам)
app.include_router(payments_router)
from app.training_ui import router as training_router  # noqa: E402  страница обучения: звонок, текст и поля заявки
app.include_router(training_router)
from app.uat_test import router as uat_test_router  # noqa: E402  «УАТ-Тест»: пробный расчёт ЗП менеджеров, только чтение
app.include_router(uat_test_router)
from app.login import router as login_router  # noqa: E402  страница входа вместо окна браузера (офисный сервер)
app.include_router(login_router)
from app.cash_ui import router as cash_router  # noqa: E402  наличные: привязка к сделкам (пробный режим)
app.include_router(cash_router)
from app.refresh_1c import router as refresh_1c_router  # noqa: E402  кнопка «Обновить из 1С»
app.include_router(refresh_1c_router)
from app.cz_ui import router as cz_router  # noqa: E402  централизованные заказчики: список, счета, платежи
app.include_router(cz_router)


def as_int(value: Any, default: int = 0) -> int:
    """Число из параметра адреса.

    Форма отчёта отправляет все свои поля, даже пустые: «дольше, с» без
    значения приезжает как `min_sec=`. Строгий разбор отвечал на это 422, и
    отбор по датам «не работал» — на самом деле падала вся страница.
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def as_date(value: Any) -> str:
    """Дата из параметра адреса или пустая строка, если её нет или она кривая."""
    text = str(value or "").strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def _with_contact_links(rows: list[dict[str, Any]], url_template: str) -> list[dict[str, Any]]:
    """Дописать ссылку на карточку контакта в Synergy — решение владельца 05.10.2026.

    Формат ссылки в `.env` (`SYNERGY_CONTACT_URL`), не в коде: угадывать чужой
    URL нельзя, а владелец однажды его сменит. Без настройки или без
    `contact_id` у звонка ссылки просто не будет — имя останется текстом.
    """
    if url_template:
        for row in rows:
            contact_id = row.get("contact_id")
            row["contact_url"] = url_template.format(id=contact_id) if contact_id else ""
    return rows


def _base_context(request: Request) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    return {
        "request": request,
        "version": __version__,
        # Снаружи дашборд живёт под /dashboard/, а nginx отдаёт приложению путь
        # уже без этой приставки. Ссылки в шаблонах строятся от неё, иначе
        # переход внутрь страницы уводит мимо дашборда и получается 404.
        "base": request.headers.get("x-forwarded-prefix", "").rstrip("/"),
        "settings": settings,
        "demo": settings.demo_mode,
        "sources_ready": settings.vats_configured and settings.synergy_configured,
        # Личный вход менеджера — 05.10.2026: отдельный nginx-location с его
        # собственным паролем, видит только свою страницу. Заголовок ставит
        # только этот location, поэтому шаблоны по нему прячут ссылки на
        # остальной дашборд — туда у менеджера всё равно нет пароля.
        "manager_view": request.headers.get("x-dash-scope") == "manager",
    }


@app.post("/api/inbound-call")
async def inbound_call(
    background: BackgroundTasks,
    call: str = Form(...),
    record: UploadFile = File(...),
    request: Request = None,  # type: ignore[assignment]
) -> Any:
    """Звонок из ВАТС: метаданные и запись, присланные российским сервером.

    ВАТС не пускает зарубежные адреса, поэтому вебхук и запись достаются
    российскому серверу, а он пересылает их сюда — в секунду окончания
    разговора. До этого звонки приходили опросом CRM раз в десять минут,
    и у части из них CRM отдавала нулевую длительность: разговор на три
    минуты выглядел сброшенным и в просев не попадал.

    Отвечаем сразу, работу делаем в фоне: распознавание занимает минуту,
    столько держать чужой запрос нельзя.
    """
    settings: Settings = request.app.state.settings
    expected = settings.inbound_hook_token
    if not expected:
        return JSONResponse({"error": "приёмник выключен"}, status_code=503)
    if request.headers.get("X-Vats-Token", "") != expected:
        logger.warning("приёмник звонков: неверный ключ")
        return JSONResponse({"error": "неверный ключ"}, status_code=403)

    try:
        meta = json.loads(call)
    except ValueError:
        return JSONResponse({"error": "метаданные не разобрались"}, status_code=400)
    audio = await record.read()
    if not audio:
        return JSONResponse({"error": "пустая запись"}, status_code=400)

    background.add_task(_handle_inbound, request.app, meta, audio)
    return {"accepted": meta.get("uid")}


@app.post("/api/call-context")
async def call_context_api(request: Request) -> Any:
    """Повод звонка по метаданным — для тех, у кого нет нашей базы.

    Правила «кто кому звонил и что из этого следует» живут в одном месте —
    `app/call_context.py`. Российскому серверу они нужны для разбора звонков
    с рекламных линий, но справочников линий, номеров и менеджеров у него
    нет: они собираются здесь. Поэтому он спрашивает готовый блок, а не
    заводит вторую копию правил — две копии разъезжаются молча.

    Ключ тот же, что у приёмника звонков: стучится тот же сервер.
    """
    settings: Settings = request.app.state.settings
    expected = settings.inbound_hook_token
    if not expected:
        return JSONResponse({"error": "приёмник выключен"}, status_code=503)
    if request.headers.get("X-Vats-Token", "") != expected:
        logger.warning("контекст звонка: неверный ключ")
        return JSONResponse({"error": "неверный ключ"}, status_code=403)

    call = await request.json()
    if not isinstance(call, dict):
        return JSONResponse({"error": "ожидается объект"}, status_code=400)

    from app import call_context

    conn = request.app.state.db
    ctx = call_context.build(conn, {
        "client_phone": call.get("client_phone") or call.get("phone") or "",
        "direction": call.get("direction") or ("in" if call.get("type") == "in" else "out"),
        "diversion": call.get("diversion") or "",
        "vats_login": call.get("vats_login") or call.get("user") or "",
        "started_at": call.get("started_at") or call.get("start") or "",
    })
    return {"context": call_context.describe(ctx), "scenario": ctx.scenario,
            "facts": ctx.as_dict()}


@app.post("/api/line-in-scope")
async def line_in_scope(request: Request) -> Any:
    """Разбираем ли звонки на эту линию. Спрашивает питерский сервер.

    Он решает это **до** скачивания записи, поэтому ручка должна быть дешёвой:
    один запрос к справочнику линий, никакой модели и никакой CRM.

    Ответ из трёх значений, и третье здесь главное:

    - `разбирать` — это общий номер компании из утверждённого списка;
    - `не разбирать` — линия убрана владельцем, либо это прямой номер
      сотрудника: такие звонки живут в потоке 2, а не в первом;
    - `не знаю` — номера нет в справочнике или ВАТС не дала ему имени.
      Тогда спрашивающий решает сам, как раньше.

    Третье значение нужно ради живого случая: номер +7 921 565-32-76 даёт
    два десятка входящих, CRM считает их рекламными, а имени от ВАТС у него
    нет. Отвечать «не разбирать» на такое — значит молча терять заявки.
    """
    settings: Settings = request.app.state.settings
    expected = settings.inbound_hook_token
    if not expected:
        return JSONResponse({"error": "приёмник выключен"}, status_code=503)
    if request.headers.get("X-Vats-Token", "") != expected:
        logger.warning("проверка линии: неверный ключ")
        return JSONResponse({"error": "неверный ключ"}, status_code=403)

    body = await request.json()
    номер = re.sub(r"\D", "", str((body or {}).get("diversion") or ""))[-10:]
    if not номер:
        return {"verdict": "не знаю", "name": "", "note": "номер линии не передан"}

    row = request.app.state.db.execute(
        "SELECT name, kind, in_scope, scope_note, is_general, owner_name "
        "FROM lines WHERE phone10 = ?", (номер,)
    ).fetchone()
    if row is None:
        return {"verdict": "не знаю", "name": "", "note": "линии нет в справочнике"}

    вид = str(row["kind"] or "")
    имя = str(row["owner_name"] or row["name"] or "")
    if not row["in_scope"]:
        вердикт = "не разбирать"
    elif row["is_general"]:
        вердикт = "разбирать"          # слово владельца сильнее данных ВАТС
    elif вид == "рекламная":
        вердикт = "разбирать"
    elif вид == "прямой":
        вердикт = "не разбирать"       # поток 2, его ведёт дашборд
    else:
        вердикт = "не знаю"
    return {"verdict": вердикт, "name": имя, "kind": вид,
            "note": row["scope_note"] or ""}


@app.post("/api/synergy-subor-hook")
async def synergy_subor_hook(background: BackgroundTasks, request: Request) -> Any:
    """Вебхук из Synergy (Автоматизации → Сценарии → «Вызвать вебхук»):
    условие «заявка изменена» — общее, шлёт на любое изменение, не только
    на смену этапа. Поэтому тело запроса используем только чтобы достать id
    заявки, а актуальный этап перепроверяем сами через API (app/subor_hook.py)
    — телу чужого вебхука верить нельзя.

    Секретность — случайный путь в nginx, не токен здесь: в поле URL
    настроек Synergy нет места для заголовков.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    logger.info("вебхук подбора техники: %s", json.dumps(payload)[:500])

    from app import subor_hook

    background.add_task(subor_hook.handle_webhook_sync, payload)
    return {"accepted": True}


@app.post("/api/synergy-deal-company-hook")
async def synergy_deal_company_hook(background: BackgroundTasks, request: Request) -> Any:
    """Вебхук из Synergy (Автоматизации → Сценарии → «Вызвать вебхук»):
    условие «сделка изменена» — общее, не по конкретному полю (ни «Начало
    работ», ни «Транспорт» не выбираются явным триггером в конструкторе
    сценариев — там только кастом-поля самой сделки). Разбирает цепочку
    сделка → транспорт → телефон исполнителя → контакт → его компания и
    пишет её в «Компания И» (custom-98), если она разошлась с текущей —
    см. app/deal_company_sync.py.

    Секретность — случайный путь в nginx, не токен здесь: в поле URL
    настроек Synergy нет места для заголовков (как и у /api/synergy-subor-hook).
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    logger.info("вебхук «Компания И»: %s", json.dumps(payload)[:500])

    from app import deal_company_sync

    background.add_task(deal_company_sync.handle_webhook_sync, payload)
    return {"accepted": True}


@app.post("/api/synergy-invoice-request-hook")
async def synergy_invoice_request_hook(background: BackgroundTasks, request: Request) -> Any:
    """Вебхук кнопки «Запросить Счет» (25.11.2026): тело — только чтобы достать номер сделки,
    остальное перечитываем из CRM (app/invoice_request.py). Секрет — случайный путь в nginx."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    logger.info("вебхук «Запросить Счет»: %s", json.dumps(payload)[:500])

    from app import invoice_request

    background.add_task(invoice_request.handle_webhook_sync, payload)
    return {"accepted": True}


@app.post("/api/synergy-upd-request-hook")
async def synergy_upd_request_hook(background: BackgroundTasks, request: Request) -> Any:
    """Вебхук кнопки «Запросить УПД» (25.11.2026): номер сделки из тела, остальное из CRM (app/upd_request.py)."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    logger.info("вебхук «Запросить УПД»: %s", json.dumps(payload)[:300])

    from app import upd_request

    background.add_task(upd_request.handle_webhook_sync, payload)
    return {"accepted": True}


@app.post("/api/synergy-period-closed-hook")
async def synergy_period_closed_hook(background: BackgroundTasks, request: Request) -> Any:
    """Вебхук сценария CRM «сделка переведена на этап Период закрыт / Работа завершена» (26.11.2026):
    номер сделки из тела, этап и всё остальное перечитываем из CRM (app/period_close.py)."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    logger.info("вебхук «Период закрыт»: %s", json.dumps(payload)[:300])

    from app import period_close

    background.add_task(period_close.handle_webhook_sync, payload)
    return {"accepted": True}


def _handle_inbound(app_ref: FastAPI, meta: dict[str, Any], audio: bytes) -> None:
    """Фоновая обработка звонка: своё соединение с базой, свои ошибки."""
    from app import inbound

    settings: Settings = app_ref.state.settings
    conn = connect(settings.db_path)
    try:
        result = inbound.process(conn, settings, meta, audio)
        logger.info("звонок %s: %s", meta.get("uid"), result)
    except Exception:  # noqa: BLE001 — фоновая задача обязана дожить до лога
        logger.exception("звонок %s: обработка упала", meta.get("uid"))
    finally:
        conn.close()



@app.get("/health")
async def health() -> dict[str, Any]:
    settings: Settings = app.state.settings
    return {
        "status": "ok",
        "version": __version__,
        "demo_mode": settings.demo_mode,
        "vats_configured": settings.vats_configured,
        "synergy_configured": settings.synergy_configured,
        "card_fields_configured": settings.card_fields_configured,
        "transcribe_enabled": settings.transcribe_enabled,
    }


@app.get("/", response_class=HTMLResponse)
async def today(request: Request, day: str | None = None) -> Any:
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    current = day or local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")

    rows = day_summary(
        conn, current,
        default_plan=settings.plan_calls_per_day,
        threshold_sec=settings.talk_threshold_sec,
    )
    ctx = _base_context(request)
    ctx.update({
        "day": current,
        "prev_day": (datetime.strptime(current, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d"),
        "next_day": (datetime.strptime(current, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d"),
        "rows": rows,
        "card_fields": CARD_FIELDS,
        "hours": range(settings.workday_start_hour, settings.workday_end_hour + 1),
        "period": period_summary(
            conn, 7,
            default_plan=settings.plan_calls_per_day,
            threshold_sec=settings.talk_threshold_sec,
            today=current,
        ),
    })
    return TEMPLATES.TemplateResponse("today.html", ctx)


BOARD_LOGINS = ("кудрин",)      # личный дашборд менеджера (план, задачи, заявки, сделки, проблемные места): владельцу виден и на /manager/кудрин


@app.get("/manager/{vats_login}", response_class=HTMLResponse)
async def manager_day(request: Request, vats_login: str, day: str | None = None) -> Any:
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    current = day or local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")

    who = next((m for m in managers(conn) if m["vats_login"] == vats_login), None)
    ctx = _base_context(request)
    ctx.update({
        "day": current,
        "manager": who,
        "vats_login": vats_login,
        "calls": calls_of_day(conn, current, vats_login),
        "card_fields": CARD_FIELDS,
        "threshold": settings.talk_threshold_sec,
    })
    if ctx["manager_view"] or vats_login in BOARD_LOGINS:
        from starlette.concurrency import run_in_threadpool
        from app import collector as co, manager_board
        client = co.SynergyClient(base_url=settings.synergy_url, token=settings.synergy_api_token) if settings.synergy_configured else None
        ctx["board"] = await run_in_threadpool(manager_board.build, conn, settings, vats_login, current, client)
        ctx["prev_day"] = (datetime.strptime(current, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        ctx["next_day"] = (datetime.strptime(current, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return TEMPLATES.TemplateResponse("manager.html", ctx)


@app.get("/messenger-sends", response_class=HTMLResponse)
async def messenger_sends_page(request: Request) -> Any:
    """Все менеджеры с разобранной перепиской — точка входа из общего меню.

    Раньше ссылка была только на персональной странице менеджера, и найти
    отчёт можно было только зная прямой адрес — владелец его не нашёл ни
    на «сегодня», ни в развёрнутом отчёте (12.10.2026). Этот экран и общая
    ссылка в меню — исправление именно этого.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    ctx = _base_context(request)
    ctx.update({"rows": messenger_sends_overview(conn, today), "today": today})
    return TEMPLATES.TemplateResponse("messenger_sends_overview.html", ctx)


@app.get("/manager/{vats_login}/messenger-sends", response_class=HTMLResponse)
async def manager_messenger_sends(
    request: Request, vats_login: str, since: str = "", until: str = "",
) -> Any:
    """Отправки презентации/списка техники через личные Telegram/MAX менеджера.

    Не часть звонкового конвейера — разовый разбор переписки владельцем
    (см. scripts/import_messenger_sends_tkachevin.py). Страница просто
    показывает то, что уже разобрано и лежит в messenger_file_sends;
    сама она ничего не досчитывает и не обновляет.

    Фильтр по датам (12.10.2026, по просьбе владельца) — без since/until
    отдаёт весь период разбора: в отличие от /report, «сегодня» здесь почти
    всегда было бы пустым экраном, данные растянуты на месяцы в прошлом.
    Быстрые периоды поэтому отталкиваются не от сегодняшней даты, а от
    последнего дня, где вообще есть данные.
    """
    conn = request.app.state.db
    who = next((m for m in managers(conn) if m["vats_login"] == vats_login), None)
    report = messenger_sends_by_day(conn, vats_login, since or None, until or None)

    quick: list[dict[str, str]] = []
    if report["available_first"] and report["available_last"]:
        last = date.fromisoformat(report["available_last"])
        quick = [
            {"name": "весь период", "since": report["available_first"], "until": report["available_last"]},
            {"name": "неделя", "since": (last - timedelta(days=6)).isoformat(), "until": report["available_last"]},
            {"name": "месяц", "since": (last - timedelta(days=29)).isoformat(), "until": report["available_last"]},
        ]

    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")

    def link(**over: Any) -> str:
        params = {"since": report["since"], "until": report["until"], **over}
        clean = {k: v for k, v in params.items() if v}
        return f"{base}/manager/{vats_login}/messenger-sends?{urlencode(clean)}"

    ctx = _base_context(request)
    ctx.update({
        "manager": who,
        "vats_login": vats_login,
        "report": report,
        "quick": quick,
        "link": link,
    })
    return TEMPLATES.TemplateResponse("messenger_sends.html", ctx)


@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, day: str | None = None,
                      since: str = "", until: str = "",
                      who: str | None = None) -> Any:
    """Период отдела поиска техники: звонки поставщикам и правки в карточках.

    Отдельный экран, а не строка в прозвоне: работа другая и меряется другим.
    Прозвон меряется планом звонков и дисциплиной карточки клиента, поиск —
    обзвоном поставщиков и тем, что после него поменялось в транспорте.

    **Фильтр по датам** — решение владельца 05.10.2026: до этого экран
    показывал только сегодня, и посмотреть прошлую неделю было нельзя никак.
    Параметры `since`/`until` и готовые периоды — те же, что в `/report`.
    `day` оставлен для старых ссылок на один день.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or as_date(day) or today
    since = as_date(since) or as_date(day) or today
    if since > until:
        since, until = until, since
    ctx = _base_context(request)
    heard = _with_contact_links(heard_checks(conn, since, until), settings.synergy_contact_url)
    ctx.update({
        "since": since,
        "until": until,
        "quick": quick_periods(today),
        "people": search_day(conn, since, until, threshold_sec=settings.talk_threshold_sec),
        "feed": search_feed(conn, since, until, who),
        "by_type": search_by_type(conn, since, until),
        "added": search_added(conn, since, until),
        "tasks": search_tasks(conn),
        "heard": heard,
        "heard_total": heard_summary(heard),
        "who": who,
    })
    return TEMPLATES.TemplateResponse("search.html", ctx)


@app.get("/search/sales", response_class=HTMLResponse)
async def search_sales_page(request: Request, since: str = "", until: str = "") -> Any:
    """Поиск техники менеджерами продаж: звонки исполнителям по заявкам.

    Для каждой заявки: сколько звонков сделали, у скольких поставщиков, какие
    цены назвали, занята ли техника и спросил ли менеджер дату освобождения.
    Плюс что ИИ предложил занести в базу «Транспорт» и как наша привязка звонков
    к заявкам сходится с тем, что проставил помощник. Цены исполнителей живут
    только здесь: в поля заявки заказчика их писать нельзя — чужая ставка.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or today
    since = as_date(since) or (date.fromisoformat(until) - timedelta(days=6)).isoformat()
    if since > until:
        since, until = until, since
    rows = sales_search_rows(conn, since, until, settings.search_sales_dept)
    ctx = _base_context(request)
    ctx.update({
        "since": since, "until": until, "quick": quick_periods(today),
        "by_order": sales_search_by_order(rows),
        "by_manager": sales_search_by_manager(rows),
        "adds": ai_transport_rows(conn, since, until),
        "compare": link_comparison(conn, since),
        "total_calls": len(rows),
        "transport_mode": settings.transport_ai_mode,
        "link_mode": settings.link_ai_mode,
        "order_url": settings.synergy_url.split("/api/")[0].rstrip("/") + "/orders/",
    })
    return TEMPLATES.TemplateResponse("search_sales.html", ctx)


KPI_DEPTS = ("прозвон",)      # страница показателей: любой активный менеджер этих отделов


@app.get("/kpi/{vats_login}", response_class=HTMLResponse)
async def kpi_page(request: Request, vats_login: str, since: str = "", until: str = "") -> Any:
    """Показатели менеджера тёплого прозвона (старые клиенты) — по уже собранным данным."""
    from app import kpi
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    q = quick_periods(today)
    until = as_date(until) or today
    since = as_date(since) or (until[:8] + "01")
    if since > until:
        since, until = until, since
    who = conn.execute("SELECT * FROM managers WHERE vats_login=? AND active=1", (vats_login,)).fetchone()
    if who and who["dept"] == "поиск":
        from app import kpi_search
        ctx = _base_context(request)
        ctx.update({"since": since, "until": until, "quick": q, "manager": who, "vats_login": vats_login,
                    "threshold": settings.talk_threshold_sec,
                    "k": kpi_search.build(conn, vats_login, since, until, settings.talk_threshold_sec)})
        return TEMPLATES.TemplateResponse("kpi_search.html", ctx)
    if not who or who["dept"] not in KPI_DEPTS:
        return HTMLResponse("Для этого менеджера показатели пока не настроены.", status_code=404)
    ctx = _base_context(request)
    ctx.update({"since": since, "until": until, "quick": q, "manager": who, "vats_login": vats_login,
                "threshold": settings.talk_threshold_sec,
                "k": kpi.build(conn, vats_login, since, until, settings.talk_threshold_sec)})
    return TEMPLATES.TemplateResponse("kpi.html", ctx)


@app.get("/kpi-search/calls", response_class=HTMLResponse)
async def kpi_search_calls(request: Request, metric: str, login: str, since: str, until: str) -> Any:
    """Звонки за цифрой на странице показателей поиска техники."""
    from app import kpi_search
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    if metric not in kpi_search.METRICS:
        return HTMLResponse("Неизвестный показатель.", status_code=404)
    since, until = as_date(since), as_date(until)
    who = next((m["display_name"] for m in managers(conn, dept="поиск") if m["vats_login"] == login), login)
    rows = kpi_search.select(conn, login, since, until, metric, settings.talk_threshold_sec)
    ctx = _base_context(request)
    ctx.update({"rows": rows, "title": kpi_search.METRICS[metric], "who": who, "since": since, "until": until,
                "back": request.headers.get("referer") or f"{ctx.get('base','')}/kpi/{login}"})
    return TEMPLATES.TemplateResponse("kpi_search_calls.html", ctx)


@app.get("/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request, since: str = "", until: str = "") -> Any:
    """Общая аналитика по звонкам: итоги отдела, по каждому менеджеру, рост по неделям.
    Список людей берётся из базы (managers), поэтому новые менеджеры появляются сами."""
    from datetime import date as _d
    from app import kpi
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or today
    since = as_date(since) or (_d.fromisoformat(until) - timedelta(days=29)).isoformat()
    if since > until:
        since, until = until, since
    depts = []
    for dept, title in (("прозвон", "Тёплый прозвон (старые клиенты)"), ("поиск", "Поиск техники")):
        logins = [(m["vats_login"], m["display_name"]) for m in managers(conn, dept=dept)]
        if logins:
            depts.append({"title": title, "dept": dept, "t": kpi.team(conn, logins, since, until, today, settings.talk_threshold_sec)})
    ctx = _base_context(request)
    ctx.update({"since": since, "until": until, "quick": quick_periods(today), "depts": depts,
                "kpi_depts": KPI_DEPTS, "threshold": settings.talk_threshold_sec})
    return TEMPLATES.TemplateResponse("analytics.html", ctx)


@app.get("/analytics/calls", response_class=HTMLResponse)
async def analytics_calls(request: Request, metric: str, since: str, until: str, login: str = "",
                          dept: str = "прозвон", outcome: str = "") -> Any:
    """Список звонков за любой цифрой аналитики: нажал на число — увидел звонки, из которых оно сложено."""
    from app import kpi
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    if metric not in kpi.METRICS:
        return HTMLResponse("Неизвестный показатель.", status_code=404)
    since, until = as_date(since), as_date(until)
    team = [m["vats_login"] for m in managers(conn, dept=dept)]
    logins = [login] if login and login in team else ([] if login else team)
    who = next((m["display_name"] for m in managers(conn, dept=dept) if m["vats_login"] == login), "Весь отдел")
    rows = kpi.calls_list(conn, logins, since, until, metric, settings.talk_threshold_sec, outcome)
    title = kpi.METRICS[metric] + (f": {outcome}" if metric == "outcome" else "")
    ctx = _base_context(request)
    ctx.update({"rows": rows, "title": title, "who": who, "since": since, "until": until, "login": login,
                "dept": dept, "back": request.headers.get("referer") or f"{ctx.get('base','')}/analytics"})
    return TEMPLATES.TemplateResponse("analytics_calls.html", ctx)


@app.get("/search/manager/{vats_login}", response_class=HTMLResponse)
async def search_manager_page(request: Request, vats_login: str, day: str | None = None,
                              since: str = "", until: str = "") -> Any:
    """Личная страница поисковика — решение владельца 05.10.2026.

    Чтобы человек мог сам себя контролировать, а не узнавать о проблемах от
    руководителя: та же сверка, что на `/search`, но по одному человеку и с
    отдельной подсветкой того, что ещё не доделано (`heard_problems`).
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or as_date(day) or today
    since = as_date(since) or as_date(day) or today
    if since > until:
        since, until = until, since

    who = next((m for m in managers(conn, dept="поиск") if m["vats_login"] == vats_login), None)
    ctx = _base_context(request)
    heard = _with_contact_links(
        heard_checks(conn, since, until, vats_login=vats_login), settings.synergy_contact_url)
    people = search_day(conn, since, until, threshold_sec=settings.talk_threshold_sec)
    ctx.update({
        "since": since,
        "until": until,
        "quick": quick_periods(today),
        "manager": who,
        "vats_login": vats_login,
        "me": next((p for p in people if p["vats_login"] == vats_login), None),
        "by_type": search_by_type(conn, since, until, vats_login=vats_login),
        "feed": search_feed(conn, since, until, vats_login),
        "heard": heard,
        "heard_total": heard_summary(heard),
        "problems": heard_problems(heard),
        "added": transport_added_cards(conn, since, until, who["display_name"] if who else None),
    })
    return TEMPLATES.TemplateResponse("search_manager.html", ctx)


@app.get("/search/plan", response_class=HTMLResponse)
async def search_plan_page(request: Request, per_day: int = 120) -> Any:
    """План обзвона поставщиков, которых ещё ни разу не прозванивали.

    Решение владельца 05.10.2026: 120 звонков в день, уже отработанные
    (у кого хоть одна карточка со статусом) в план не идут. Список живой —
    разбивка по дням пересчитывается из текущего состояния карточек при
    каждом открытии, а не хранится отдельной выгрузкой. Логика отбора —
    `search_cold_suppliers`.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    ctx = _base_context(request)
    per_day = per_day if per_day > 0 else 120
    pool = _with_contact_links(search_cold_suppliers(conn), settings.synergy_contact_url)
    days = [pool[i:i + per_day] for i in range(0, len(pool), per_day)]
    ctx.update({
        "pool_total": len(pool),
        "per_day": per_day,
        "days": days,
    })
    return TEMPLATES.TemplateResponse("search_plan.html", ctx)


def split_turns(transcript: str | None) -> list[tuple[str, str]]:
    """Расшифровку — репликами с именем стороны, а не сплошным полотном.

    Распознавание отдаёт по одной строке на дорожку: `operator: …` и
    `client: …`. Читать это подряд невозможно, а слушая запись, глазами
    ищешь именно «кто что сказал». Поэтому строка режется на предложения
    и показывается с подписью стороны.
    """
    имена = {"operator": "менеджер", "client": "клиент", "speaker": "сторона"}
    куски: list[tuple[str, str]] = []
    for line in (transcript or "").splitlines():
        голова, _, тело = line.partition(":")
        кто = имена.get(голова.strip(), голова.strip() or "сторона")
        тело = тело.strip()
        if тело:
            куски.append((кто, тело))
    return куски


@app.get("/ads", response_class=HTMLResponse)
async def ads(request: Request, since: str = "", until: str = "",
              verdict: str = "", min_sec: str = "") -> Any:
    """Звонки с рекламных линий: разбор и отметки человека.

    Заявку по таким звонкам CRM заводит сама, ещё до всякого разбора. Здесь
    другое — смотрим содержание и помечаем, верно ли разобрано. Отметки и
    есть смысл экрана: из них растёт проверочный набор, без которого смену
    модели нельзя измерить, можно только поверить.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or today
    since = as_date(since) or (date.fromisoformat(until) - timedelta(days=6)).isoformat()
    if since > until:
        since, until = until, since
    порог = as_int(min_sec) or settings.inbound_min_duration_sec

    где = ["k.local_date BETWEEN ? AND ?", "k.duration_sec >= ?"]
    параметры: list[Any] = [since, until, порог]
    if verdict == "none":
        где.append("COALESCE(a.verdict, '') = ''")
    elif verdict:
        где.append("a.verdict = ?")
        параметры.append(verdict)

    rows = [dict(r) for r in conn.execute(f"""
        SELECT a.call_uid, a.line, a.transcript, a.analysis_json, a.verdict,
               a.verdict_note, a.verdict_at, k.started_at, k.duration_sec, k.client_phone
        FROM ad_calls a JOIN calls k ON k.uid = a.call_uid
        WHERE {' AND '.join(где)}
        ORDER BY k.started_at DESC
    """, параметры)]
    for row in rows:
        row["analysis"] = parsed_analysis(row.get("analysis_json"))
        row["turns"] = split_turns(row.get("transcript"))

    оценки = [r["analysis"]["quality"] for r in rows
              if (r["analysis"] or {}).get("quality") not in (None, "")]
    totals = {
        "all": len(rows),
        "requests": sum(1 for r in rows if (r["analysis"] or {}).get("is_request")),
        "equipment": sum(1 for r in rows if (r["analysis"] or {}).get("equipment")),
        "avg_quality": f"{sum(оценки) / len(оценки):.1f}".replace(".", ",") if оценки else "—",
        "right": sum(1 for r in rows if r["verdict"] == "верно"),
        "wrong": sum(1 for r in rows if r["verdict"] == "неверно"),
        "unmarked": sum(1 for r in rows if not r["verdict"]),
    }
    ctx = _base_context(request)
    ctx.update({"rows": rows, "totals": totals, "since": since, "until": until,
                "verdict": verdict, "min_sec": порог,
                "back": f"{ctx['base']}/ads?since={since}&until={until}"
                        + (f"&verdict={verdict}" if verdict else "")})
    return TEMPLATES.TemplateResponse("ads.html", ctx)


@app.post("/ads/mark")
async def ads_mark(request: Request, call_uid: str = Form(...), verdict: str = Form(""),
                   note: str = Form(""), back: str = Form("")) -> Any:
    """Отметка человека по одному разбору. Сам разбор не трогаем."""
    conn = request.app.state.db
    save_ad_verdict(conn, call_uid, verdict.strip(), note.strip(),
                    datetime.now(timezone.utc).isoformat())
    conn.commit()
    ctx = _base_context(request)
    адрес = back or f"{ctx['base']}/ads"
    return RedirectResponse(f"{адрес}#c{call_uid}", status_code=303)


@app.get("/digest", response_class=HTMLResponse)
async def digest_page(
    request: Request, since: str = "", until: str = "", manager: str = "",
) -> Any:
    """Выжимка для планёрки — решение владельца 05.10.2026.

    Не новый разбор, а подсветка того, что уже посчитал почасовой разбор
    звонков: где менеджер не дожал разговор, где заявка зависла без движения,
    где был разговор про технику, а заявки нет вовсе, и три-пять самых
    поучительных звонков на человека — обсуждать на планёрке.

    «Заявки без движения» — отдельное окно (45 дней), не зависящее от
    выбранного периода звонков: зависшая заявка интересна сама по себе, а не
    потому, что по ней вчера звонили.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or today
    since = as_date(since) or until
    if since > until:
        since, until = until, since

    who = next((m for m in managers(conn) if m["vats_login"] == manager), None)
    digest = digest_rows(conn, since, until, manager or None, settings.talk_threshold_sec)

    stale_since = (date.fromisoformat(today) - timedelta(days=45)).isoformat()
    stale_orders = orders_of_period(conn, stale_since, today, kind="rop")
    if who:
        stale_orders = [o for o in stale_orders if o.get("responsible") == who["display_name"]]

    ctx = _base_context(request)
    ctx.update({
        "since": since,
        "until": until,
        "quick": quick_periods(today),
        "manager_login": manager,
        "manager": who,
        "all_managers": managers(conn),
        "underdelivered": digest["underdelivered"],
        "talked_no_order": digest["talked_no_order"],
        "stale_orders": stale_orders,
        "stale_since": stale_since,
        "coaching": coaching_picks(digest["rows"]),
        "total_calls": len(digest["rows"]),
    })
    return TEMPLATES.TemplateResponse("digest.html", ctx)


@app.get("/report", response_class=HTMLResponse)
async def report(
    request: Request, since: str = "", until: str = "",
    day: str | None = None, days: str = "", manager: str | None = None,
    need: str = "", objects: str = "", inn: str = "", task: str = "",
    contact: str = "", company: str = "", orders: str = "",
    transcript: str = "", missed: str = "", q: str = "", min_sec: str = "",
) -> Any:
    """Развёрнутая таблица: что произошло по каждому разговору.

    Период задаётся датами «с» и «по». Старый вид ссылки (`day` + `days`)
    понимаем по-прежнему: на него ведут ссылки с других экранов.

    Каждая колонка фильтруется отдельно: «покажи разговоры без записанной
    потребности», «где поставлена задача», «где разбор нашёл упущенное».
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    until = as_date(until) or as_date(day) or today
    since = as_date(since) or (
        date.fromisoformat(until) - timedelta(days=max(as_int(days), 1) - 1)
    ).isoformat()
    if since > until:
        since, until = until, since

    filters = {
        "need": need, "objects": objects, "inn": inn, "task": task,
        "contact": contact, "company": company, "orders": orders,
        "transcript": transcript, "missed": missed, "q": q,
        "min_sec": as_int(min_sec),
    }
    rows = report_rows(conn, since, until, manager, settings.talk_threshold_sec, filters)
    ctx = _base_context(request)
    ctx.update({
        "since": since,
        "until": until,
        "quick": quick_periods(today),
        "manager_login": manager,
        "manager": next((m for m in managers(conn) if m["vats_login"] == manager), None),
        "all_managers": managers(conn),
        "rows": rows,
        "totals": report_totals(rows),
        "filters": filters,
        "filters_on": any(value not in ("", 0, None) for value in filters.values()),
        "link": report_link(ctx["base"], since, until, manager, filters),
        "card_window_min": settings.card_window_min,
        "order_window_hours": settings.order_window_hours,
        "threshold": settings.talk_threshold_sec,
    })
    return TEMPLATES.TemplateResponse("report.html", ctx)


def quick_periods(today: str) -> list[dict[str, str]]:
    """Готовые периоды для шапки отчёта.

    Отчёт открывается на сегодняшний день, и в тихий день он пуст. Пустая
    страница без единой кнопки читается как «сервис сломался» — так и вышло
    28.09.2026. Поэтому рядом с полями дат всегда лежат три готовых периода:
    промахнуться некуда.
    """
    end = date.fromisoformat(today)
    return [
        {"name": "сегодня", "since": today, "until": today},
        {"name": "неделя", "since": (end - timedelta(days=6)).isoformat(), "until": today},
        {"name": "месяц", "since": (end - timedelta(days=29)).isoformat(), "until": today},
    ]


def report_link(
    base: str, since: str, until: str, manager: str | None, filters: dict[str, Any],
):
    """Ссылка на тот же отчёт с изменённым параметром — для переключателей в шапке.

    Фильтры в заголовке таблицы работают ссылками, а не формой с кнопкой:
    так отбор занимает одну строку и переживает перезагрузку страницы.
    """
    current = {"since": since, "until": until, "manager": manager or "", **filters}

    def build(**over: Any) -> str:
        params = {**current, **over}
        clean = {key: value for key, value in params.items() if value not in ("", 0, None)}
        return f"{base}/report?{urlencode(clean)}"

    return build


@app.get("/leads", response_class=HTMLResponse)
async def leads_page(
    request: Request, since: str = "", until: str = "", manager: str = "",
    mode: str = "open", min_sec: str = "",
) -> Any:
    """Входящие звонки менеджерам, по которым заявки нет.

    Клиент звонит менеджеру напрямую и просит технику. Если менеджер не завёл
    заявку — о просьбе не знает никто. Здесь дешёвая проверка по метаданным:
    разговор был, заявки за сутки после него не появилось.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    until = as_date(until) or local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    since = as_date(since) or (date.fromisoformat(until) - timedelta(days=6)).isoformat()
    if since > until:
        since, until = until, since
    threshold = as_int(min_sec) or settings.inbound_min_duration_sec

    rows = inbound_rows(conn, since, until, only_open=(mode != "all"),
                        manager=manager or None, min_sec=threshold)
    ctx = _base_context(request)
    ctx.update({
        "since": since, "until": until, "mode": mode, "manager_login": manager,
        "min_sec": threshold, "rows": rows,
        "all_managers": managers(conn),
        "totals": inbound_totals(conn, since, until, threshold),
        "wait_hours": settings.inbound_wait_hours,
        "window_hours": settings.inbound_order_window_hours,
        "records_dir": settings.records_dir,
    })
    return TEMPLATES.TemplateResponse("leads.html", ctx)


@app.get("/leads/dismiss/{uid}")
async def leads_dismiss(request: Request, uid: str, back: int = 0) -> Any:
    """Пометить звонок как «запроса не было» — или вернуть его в список.

    Строка не удаляется: по отметкам потом считается, насколько точно отбор
    находит настоящие запросы.
    """
    conn = request.app.state.db
    dismiss_inbound(conn, uid, datetime.now(timezone.utc).isoformat(), back=bool(back))
    conn.commit()
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return RedirectResponse(f"{base}/leads", status_code=303)


@app.get("/trial", response_class=HTMLResponse)
async def trial_page(
    request: Request, since: str = "", until: str = "", show: str = "",
) -> Any:
    """Пробный прогон просева рядом с тем, что система решила в тот день.

    Заявки по этому экрану не создаются и боевой просев не трогается: это
    примерка новой головы и новых правил на прошедшем дне.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    until = as_date(until) or (local_now(settings.timezone_offset_hours)
                               - timedelta(days=1)).strftime("%Y-%m-%d")
    since = as_date(since) or until
    if since > until:
        since, until = until, since

    # «Всё» для счётчиков считаем по полному прогону, а показываем по
    # умолчанию только те разговоры, где заявка есть хоть с одной стороны.
    всё = trial_rows(conn, since, until, "все")
    rows = trial_rows(conn, since, until, show or "есть")
    ctx = _base_context(request)
    ctx.update({
        "since": since, "until": until, "show": show, "calls": rows,
        "всего": len(всё),
        "было": sum(1 for r in всё if r["live_lead"]),
        "стало": sum(1 for r in всё if r["trial_lead"]),
        "новые": sum(1 for r in всё if r["trial_lead"] and not r["live_lead"]),
        "пропали": sum(1 for r in всё if r["live_lead"] and not r["trial_lead"]),
        "размечено": sum(1 for r in всё if r["verdict"]),
        "голова": всё[0]["engine"] if всё else "",
    })
    return TEMPLATES.TemplateResponse("trial.html", ctx)


@app.post("/trial/mark")
async def trial_mark(
    request: Request, call_uid: str = Form(...), verdict: str = Form(...),
    note: str = Form(""), back: str = Form(""),
) -> Any:
    """Отметка владельца по пробному прогону. В CRM ничего не трогает."""
    from app.db import save_trial_verdict

    conn = request.app.state.db
    save_trial_verdict(conn, call_uid, verdict.strip(), note.strip(),
                       datetime.now(timezone.utc).isoformat())
    conn.commit()
    ctx = _base_context(request)
    адрес = back or f"{ctx['base']}/trial"
    return RedirectResponse(f"{адрес}#c{call_uid}", status_code=303)


@app.get("/caught", response_class=HTMLResponse)
async def caught_page(
    request: Request, since: str = "", until: str = "", verdict: str = "",
) -> Any:
    """Пойманные запросы потока 2 — послушать и разметить.

    Экран учебный, а не рабочий: заявки отсюда не создаются. Владелец слушает
    разговор, смотрит, что из него понял просев, и пишет, в чём тот ошибся.
    Из пояснений растут правила, которым мы учим модель.
    """
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    until = as_date(until) or local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    since = as_date(since) or (date.fromisoformat(until) - timedelta(days=13)).isoformat()
    if since > until:
        since, until = until, since

    всё = caught_rows(conn, since, until, None)
    rows = [r for r in всё if (not r["verdict"] if verdict == "нет" else r["verdict"] == verdict)] \
        if verdict else всё
    ctx = _base_context(request)
    ctx.update({
        "since": since, "until": until, "verdict": verdict, "calls": rows,
        "всего": len(всё),
        "размечено": sum(1 for r in всё if r["verdict"]),
        "верно": sum(1 for r in всё if r["verdict"] == "верно"),
        "неверно": sum(1 for r in всё if r["verdict"] == "неверно"),
        "спорно": sum(1 for r in всё if r["verdict"] == "спорно"),
    })
    return TEMPLATES.TemplateResponse("caught.html", ctx)


@app.post("/caught/mark")
async def caught_mark_post(
    request: Request, call_uid: str = Form(...), verdict: str = Form(...),
    note: str = Form(""), back: str = Form(""),
) -> Any:
    """Отметка владельца по пойманному запросу. В CRM ничего не трогает."""
    from app.db import save_screen_verdict

    conn = request.app.state.db
    save_screen_verdict(conn, call_uid, verdict.strip(), note.strip(),
                        datetime.now(timezone.utc).isoformat())
    conn.commit()
    ctx = _base_context(request)
    адрес = back or f"{ctx['base']}/caught"
    return RedirectResponse(f"{адрес}#c{call_uid}", status_code=303)


@app.get("/leads/judge/{uid}")
async def leads_judge(request: Request, uid: str, verdict: str = "") -> Any:
    """Вердикт человека по уже заведённой заявке: «верная» или «лишняя».

    С 18.09.2026 заявка заводится сразу после разговора, а смотрят её потом:
    за три часа ожидания заказчик успевает найти технику в другом месте.
    Отметка нужна не для отчётности — по ней считается точность на живом
    потоке, и видно, когда запрос к модели пора править.

    Заявку в CRM отметка не трогает: лишнюю закрывает человек там, где виден
    весь контекст.
    """
    conn = request.app.state.db
    judge_screen(conn, uid, verdict, datetime.now(timezone.utc).isoformat())
    conn.commit()
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return RedirectResponse(f"{base}/leads", status_code=303)


@app.get("/leads/approve/{uid}")
async def leads_approve(request: Request, uid: str, back: int = 0) -> Any:
    """Подтвердить находку: по ней будет заведена заявка в CRM.

    Заявка создаётся не здесь, а ближайшим часовым запуском: распознавание
    записи целиком занимает минуты, столько держать страницу нельзя.
    """
    conn = request.app.state.db
    approve_screen(conn, uid, datetime.now(timezone.utc).isoformat(), back=bool(back))
    conn.commit()
    base = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    return RedirectResponse(f"{base}/leads", status_code=303)


@app.get("/motivation", response_class=HTMLResponse)
async def motivation_page(request: Request, who: str = "ткачевин", p: str = "week") -> Any:
    """Мотивация менеджеров: недельные показатели в графиках и сравнение с прошлой неделей (только владелец)."""
    from fastapi import HTTPException
    from starlette.concurrency import run_in_threadpool
    from app import motivation
    ctx = _base_context(request)
    if ctx["manager_view"]:
        raise HTTPException(status_code=404)
    logins = [m[0] for m in motivation.MANAGERS]
    who = who if who in logins else logins[0]
    conn = request.app.state.db
    names = {r["vats_login"]: r["display_name"] for r in conn.execute("SELECT vats_login, display_name FROM managers")}
    data = await run_in_threadpool(motivation.build, conn, who, None, p)
    ctx.update(data=data, who=who, tabs=[(l, " ".join(names.get(l, l).split()[:2])) for l in logins], periods=list(motivation.PERIODS.items()), cache_time=motivation.cache_time(), rate=int(motivation.BONUS_RATE * 100))
    return TEMPLATES.TemplateResponse("motivation.html", ctx)


@app.get("/quality", response_class=HTMLResponse)
async def quality_page(request: Request) -> Any:
    """Точность просева на проверочном наборе — цифрой, а не на ощупь.

    Отметки «заявка верная» и «запроса не было» на странице находок копятся,
    но по ним нельзя судить о правках запроса: набор звонков каждый день
    разный. Поэтому качество меряется на постоянном наборе с известными
    ответами, а сюда выводится последний замер и вся история — видно, какая
    правка что дала.
    """
    settings: Settings = request.app.state.settings
    data_dir = Path(settings.db_path).parent
    ctx = _base_context(request)
    ctx.update({"run": None, "errors": [], "kinds": [], "history": [],
                "checkset_n": 0, "checkset_date": ""})

    checkset_path = Path(__file__).resolve().parents[1] / "checkset" / "inbound-screening.json"
    kind_names: dict[str, str] = {}
    if checkset_path.exists():
        doc = json.loads(checkset_path.read_text(encoding="utf-8"))
        kind_names = doc.get("виды ошибок") or {}
        ctx["checkset_n"] = doc.get("разговоров") or len(doc.get("items") or [])
        ctx["checkset_date"] = doc.get("размечено") or ""

    last_path = data_dir / "screening_last.json"
    if last_path.exists():
        last = json.loads(last_path.read_text(encoding="utf-8"))
        ctx["run"] = last
        errors = [i for i in last.get("items", [])
                  if i.get("predicted") and i["predicted"] != i["label"]]
        ctx["errors"] = errors
        counts: dict[str, int] = {}
        for item in errors:
            if item["predicted"] == "request":
                counts[item.get("kind") or "прочее"] = counts.get(item.get("kind") or "прочее", 0) + 1
        ctx["kinds"] = [(k, n, kind_names.get(k, "разбирается"))
                        for k, n in sorted(counts.items(), key=lambda x: -x[1])]

    # Точность на живом потоке: отметки «верная»/«лишняя» по заведённым заявкам.
    # Проверочный набор показывает, что даёт правка запроса; эта цифра — что
    # получается на самом деле, на звонках, которых в наборе не было.
    conn = request.app.state.db
    live = dict(conn.execute(
        "SELECT verdict, COUNT(*) FROM screens "
        "WHERE created_order_id IS NOT NULL AND verdict <> '' GROUP BY verdict"
    ).fetchall())
    live_ok, live_wrong = live.get("ok", 0), live.get("wrong", 0)
    waiting = conn.execute(
        "SELECT COUNT(*) FROM screens WHERE created_order_id IS NOT NULL AND verdict = ''"
    ).fetchone()[0]
    ctx.update({
        "live_ok": live_ok, "live_wrong": live_wrong, "live_waiting": waiting,
        "live_precision": round(live_ok / (live_ok + live_wrong) * 100, 1)
        if (live_ok + live_wrong) else None,
    })

    # Остаток на счёте модели: конвейер уже вставал молча, когда деньги
    # кончились посреди дня.
    from app.stats import openai_balance, openai_spend

    today = local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    ctx["spend_today"] = openai_spend(str(data_dir), today)
    ctx["balance"] = openai_balance(str(data_dir), settings.openai_topup_usd,
                                    settings.openai_topup_at)

    runs_path = data_dir / "screening_runs.jsonl"
    if runs_path.exists():
        rows = []
        for line in runs_path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        ctx["history"] = list(reversed(rows))[:20]

    return TEMPLATES.TemplateResponse("quality.html", ctx)


@app.get("/record/{uid}.mp3")
async def record_file(request: Request, uid: str) -> Any:
    """Отдать скачанную запись разговора, если она уже лежит на сервере.

    Сама ВАТС записи наружу не отдаёт: они доступны только с российского
    адреса. Поэтому слушать можно то, что уже скачано `fetch_records.py`.
    """
    settings: Settings = request.app.state.settings
    path = Path(settings.records_dir) / f"{uid}.mp3"
    if not path.exists():
        return HTMLResponse("Запись ещё не скачана", status_code=404)
    return FileResponse(path, media_type="audio/mpeg")



CHANNELS_FILE = Path(__file__).resolve().parents[1] / "data" / "warehouse" / "channels.json"
CHANNEL_STAGES = [
    ("calls", "Звонков", "все входящие на линию канала", lambda r: True),
    ("talked", "Разговор ≥ 20 с", "длительность звонка из ВАТС не меньше 20 секунд", lambda r: r["talked"]),
    ("client", "Клиент в CRM", "по телефону звонившего найден контакт Synergy", lambda r: bool(r["contact_id"])),
    ("order", "Заявка", "у контакта есть заявка, созданная в течение 3 часов после звонка", lambda r: bool(r["order_id"])),
    ("won", "Заявка выиграна", "заявка на этапе типа «выиграна» в Synergy", lambda r: r["order_kind"] == "won"),
    ("deal", "Сделка", "заявка связана со сделкой в Synergy", lambda r: bool(r["deal_id"])),
    ("paid", "Оплата", "по сделке есть платёж-приход (платежи Synergy) или сумма оплат в финансах сделки (1С)", lambda r: r["paid"]),
]


def _channels_data() -> tuple[list[dict], str]:
    try:
        rows = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
        stamp = datetime.fromtimestamp(CHANNELS_FILE.stat().st_mtime).strftime("%d.%m %H:%M")
    except (OSError, ValueError):
        return [], "нет данных"
    return rows, stamp


def _channels_context(request: Request, channel: str, stage: str, days: int, item: str) -> dict:
    """Контекст страницы «Каналы» и окна с подробностями (09.12.2026).

    Данные — из склада (mart.ad_call_funnel), файл выгружает scripts/warehouse_ads.sh после каждой загрузки.
    """
    ctx = _base_context(request)
    if ctx["manager_view"]:
        from fastapi import HTTPException
        raise HTTPException(status_code=404)
    rows, stamp = _channels_data()
    if days:
        cut = (date.today() - timedelta(days=days)).isoformat()
        rows = [r for r in rows if (r["started_at"] or "")[:10] >= cut]
    stats: dict[str, dict] = {}
    for r in rows:
        s = stats.setdefault(r["channel"], {k: 0 for k, *_ in CHANNEL_STAGES} | {"sum_z": 0.0, "delta": 0.0})
        for key, _l, _h, fn in CHANNEL_STAGES:
            if fn(r):
                s[key] += 1
        if r["paid"]:
            s["sum_z"] += r["sum_z"] or 0
            s["delta"] += (r["sum_z"] or 0) - (r["sum_i"] or 0) if r["sum_z"] is not None else 0
    order = sorted(stats.items(), key=lambda kv: -kv[1]["calls"])
    items: list[tuple[str, str, dict]] = []
    if channel:                                   # разбивка канала по объявлениям (Авито), если они определены
        by_item: dict[str, dict] = {}
        for r in rows:
            if r["channel"] != channel or not r.get("item_id"):
                continue
            s = by_item.setdefault(r["item_id"], {k: 0 for k, *_ in CHANNEL_STAGES} | {"title": r.get("item_title") or ""})
            for key, _l, _h, fn in CHANNEL_STAGES:
                if fn(r):
                    s[key] += 1
        items = sorted(((i, s["title"], s) for i, s in by_item.items()), key=lambda x: -x[2]["calls"])
    total = {k: sum(s[k] for _, s in order) for k in (*[k for k, *_ in CHANNEL_STAGES], "sum_z", "delta")}
    detail = []
    if channel or stage:
        fn = next((f for k, _l, _h, f in CHANNEL_STAGES if k == stage), CHANNEL_STAGES[0][3])
        detail = [r for r in rows if (not channel or r["channel"] == channel) and (not item or r.get("item_id") == item) and fn(r)][:300]
    avito = None
    try:
        raw = json.loads((CHANNELS_FILE.parent / "avito_cost.json").read_text(encoding="utf-8"))
        lines = []
        for it in raw.get("items") or []:
            sp = float(it["spend"] or 0)
            lines.append(it | {"spend": sp,
                               "per_call": sp / it["calls"] if it["calls"] and sp else None,
                               "per_order": sp / it["orders"] if it["orders"] and sp else None,
                               "per_won": sp / it["won"] if it["won"] and sp else None})
        acc = [a for a in raw.get("account") or [] if a["month"] >= "2026-11"]
        tot = {k: sum(x[k] for x in lines) for k in ("spend", "calls", "orders", "won", "deals")}
        avito = {"rows": lines, "total": tot,
                 "per_call": tot["spend"] / tot["calls"] if tot["calls"] else None,
                 "per_order": tot["spend"] / tot["orders"] if tot["orders"] else None,
                 "per_won": tot["spend"] / tot["won"] if tot["won"] else None,
                 "account": sum(float(a["value"] or 0) for a in acc),
                 "idle": sum(1 for x in lines if x["spend"] > 0 and not x["calls"])}
    except (OSError, ValueError):
        pass
    if avito:                                    # расход и стоимость — в таблицу объявлений (окно канала)
        cost_map = {r["item_id"]: r for r in avito["rows"]}
        for _iid, _title, _s in items:
            _s["cost"] = cost_map.get(_iid)
    charts: dict[str, str] = {}
    if rows:
        from app import charts as ch
        from collections import Counter
        top = [name for name, _ in order[:5]]
        days_all = sorted({(r["started_at"] or "")[:10] for r in rows if r["started_at"]})
        d0 = date.fromisoformat(days_all[0])
        wk0 = d0 - timedelta(days=d0.weekday())
        nweeks = (date.fromisoformat(days_all[-1]) - wk0).days // 7 + 1
        cnt: dict[str, list[float]] = {n: [0.0] * nweeks for n in top}
        tot_w = [0.0] * nweeks
        for r in rows:
            w = (date.fromisoformat(r["started_at"][:10]) - wk0).days // 7
            tot_w[w] += 1
            if r["channel"] in cnt:
                cnt[r["channel"]][w] += 1
        labels = [(wk0 + timedelta(weeks=i)).strftime("%d.%m") for i in range(nweeks)]
        charts["weekly"] = ch.multi_line([("Всего", tot_w)] + [(n, cnt[n]) for n in top], labels, "зв.")
        charts["funnel"] = ch.hbars_grouped([(n, [s["calls"], s["order"], s["won"]]) for n, s in order],
                                            ["Звонков", "Заявок", "Заявка выиграна"])
    if avito_raw_ok := (avito is not None):
        from app import charts as ch
        acc: dict[str, float] = {}
        for a in raw.get("account") or []:
            acc[a["month"]] = acc.get(a["month"], 0.0) + float(a["value"] or 0)
        cm = {c["month"]: c["calls"] for c in raw.get("calls_month") or []}
        months = sorted(m for m in acc if m in cm)
        mlab = lambda m: ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"][int(m[5:]) - 1]  # noqa: E731
        if months:
            charts["av_spend"] = ch.bars([(mlab(m), acc[m] / 1000) for m in months], "тыс. ₽", last_partial=True, width=420, height=210)
            charts["av_calls"] = ch.bars([(mlab(m), cm[m]) for m in months], "зв.", color="#d9822b", last_partial=True, width=420, height=210)
            charts["av_cpc"] = ch.multi_line([("₽ за звонок", [acc[m] / cm[m] if cm[m] else 0 for m in months])],
                                             [mlab(m) for m in months], "₽", width=420, height=210)
    ctx.update(charts=charts, avito=avito, stages=[(k, l, h) for k, l, h, _ in CHANNEL_STAGES], stats=order, total=total, channel=channel, stage=stage,
               days=days, detail=detail, stamp=stamp, n=len(rows), items=items, item=item,
               item_matched=sum(1 for r in rows if r.get('item_id')),
               stage_label=next((l for k, l, *_ in CHANNEL_STAGES if k == stage), "Звонков"),
               synergy="https://app.synergycrm.ru")
    return ctx


@app.get("/channels", response_class=HTMLResponse)
async def channels_page(request: Request, days: int = 0) -> Any:
    """Каналы рекламы: воронка звонок → заявка → сделка → оплата; подробности открываются окном поверх страницы."""
    return TEMPLATES.TemplateResponse("channels.html", _channels_context(request, "", "", days, ""))


@app.get("/channels/detail", response_class=HTMLResponse)
async def channels_detail(request: Request, channel: str = "", stage: str = "", days: int = 0, item: str = "") -> Any:
    """Содержимое окна: разбивка канала по объявлениям и список звонков (фрагмент без шапки сайта)."""
    return TEMPLATES.TemplateResponse("channels_detail.html", _channels_context(request, channel, stage, days, item))


@app.get("/outbound", response_class=HTMLResponse)
async def outbound_page(request: Request, days: int = 7, kind: str = "requests") -> Any:
    """Поток 5: заявки из исходящих звонков менеджеров (09.12.2026)."""
    from app import outbound as outbound_mod
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    ctx = _base_context(request)
    if ctx["manager_view"]:
        from fastapi import HTTPException
        raise HTTPException(status_code=404)
    days = max(1, min(int(days), 60))
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='out_screens'").fetchone()
    rows = []
    if exists:
        where = "k.local_date >= ?"
        if kind == "requests":
            where += " AND s.is_request = 1"
        elif kind == "existing":
            where += " AND s.about_existing = 1"
        for r in conn.execute(
            f"""SELECT s.*, k.started_at, k.client_phone, k.duration_sec, k.uid,
                       m.display_name
                  FROM out_screens s JOIN calls k ON k.uid = s.call_uid
                  LEFT JOIN managers m ON m.vats_login = k.vats_login
                 WHERE {where} ORDER BY k.started_at DESC LIMIT 300""", (since,)):
            item = dict(r)
            item["verdict"] = json.loads(r["verdict_json"] or "{}")
            rows.append(item)
        total = conn.execute(
            "SELECT count(*), sum(is_request), sum(about_existing), sum(created_order_id IS NOT NULL) "
            "FROM out_screens s JOIN calls k ON k.uid = s.call_uid WHERE k.local_date >= ?",
            (since,)).fetchone()
    else:
        total = (0, 0, 0, 0)
    ctx.update({"rows": rows, "days": days, "kind": kind, "mode": settings.outbound_mode,
                "depts": settings.outbound_depts,
                "total": total[0] or 0, "found": total[1] or 0,
                "existing": total[2] or 0, "created": total[3] or 0})
    return TEMPLATES.TemplateResponse("outbound.html", ctx)


# «Мои» менеджеры владельца: Ткачевин и Кудрин (прозвон), Никитин (поиск).
MY_MANAGERS = ("ткачевин", "кудрин", "никитин")


@app.get("/orders", response_class=HTMLResponse)
async def orders_page(
    request: Request, since: str = "", until: str = "", kind: str = "", who: str = "mine",
) -> Any:
    """Заявки за период и чем они кончились. По умолчанию — только «мои» менеджеры."""
    settings: Settings = request.app.state.settings
    conn = request.app.state.db
    until = as_date(until) or local_now(settings.timezone_offset_hours).strftime("%Y-%m-%d")
    since = as_date(since) or (date.fromisoformat(until) - timedelta(days=13)).isoformat()
    if since > until:
        since, until = until, since

    # Считаем по всем заявкам периода, а не по отфильтрованным: иначе цифра
    # «нужна помощь» прыгает при переключении вкладки, и по ней нельзя перейти.
    everything = orders_of_period(conn, since, until, None,
                                  logins=None if who == "all" else MY_MANAGERS)
    if kind == "rop":
        rows = [r for r in everything if r["needs_rop"]]
    elif kind == "lost":
        rows = [r for r in everything if r["stage_kind"] == "lost"]
    elif kind == "won":
        rows = [r for r in everything if r["stage_kind"] == "won"]
    elif kind == "open":
        rows = [r for r in everything if r["stage_kind"] not in ("won", "lost")]
    else:
        rows = everything
    ctx = _base_context(request)
    ctx.update({
        "since": since, "until": until, "kind": kind, "orders": rows, "who": who,
        "total": len(everything),
        "won": sum(1 for r in everything if r["stage_kind"] == "won"),
        "lost": sum(1 for r in everything if r["stage_kind"] == "lost"),
        "analyzed": sum(1 for r in everything if r["verdict"]),
        "rop": sum(1 for r in everything if r["needs_rop"]),
    })
    return TEMPLATES.TemplateResponse("orders.html", ctx)


@app.get("/order/{order_id}", response_class=HTMLResponse)
async def order_page(request: Request, order_id: str) -> Any:
    """Одна заявка: что было в разговорах после неё и почему она не стала сделкой."""
    conn = request.app.state.db
    order = order_detail(conn, order_id)
    if order:
        # Расшифровка — сразу на странице, разворачиваемыми репликами, а не
        # отдельной ссылкой на /call/{uid}: РОП физически не успевает слушать
        # запись каждого звонка, нужно всё в одном месте (владелец, 15.11.2026).
        for c in order["calls"]:
            c["turns"] = split_turns(c.get("transcript_text"))
    ctx = _base_context(request)
    ctx.update({"order": order, "order_id": order_id})
    return TEMPLATES.TemplateResponse("order.html", ctx)


@app.post("/order/{order_id}/comment")
async def order_comment_post(request: Request, order_id: str, author: str = Form(""),
                             comment: str = Form(""), back: str = Form("")) -> Any:
    """Заметка РОПа по заявке — своя, не в Synergy (см. order.html)."""
    conn = request.app.state.db
    if comment.strip():
        save_order_comment(conn, order_id, author.strip(), comment.strip(),
                           datetime.now(timezone.utc).isoformat())
        conn.commit()
    ctx = _base_context(request)
    адрес = back or f"{ctx['base']}/order/{order_id}"
    return RedirectResponse(адрес, status_code=303)


@app.get("/call/{uid}", response_class=HTMLResponse)
async def call_page(request: Request, uid: str) -> Any:
    conn = request.app.state.db
    ctx = _base_context(request)
    ctx.update({"call": call_detail(conn, uid), "card_fields": CARD_FIELDS})
    return TEMPLATES.TemplateResponse("call.html", ctx)


from app.roles import apply_role  # noqa: E402  в самом конце: к этому месту все ручки уже объявлены
_dropped = apply_role(app, get_settings().role)
if _dropped:
    logger.info("роль %s: убрано ручек другой роли: %s", get_settings().role, _dropped)
