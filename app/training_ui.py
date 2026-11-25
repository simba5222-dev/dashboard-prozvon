"""Страница обучения (/training): послушать звонок, поправить текст и занести поля заявки.

Сделана 24.11.2026 по задаче владельца. Сотрудник слушает звонки (в первую очередь
пришедшие с рекламы) и после прослушки заполняет поля заявки, созданной при звонке.
Здесь те же поля, что в CRM Synergy, и при сохранении они сразу пишутся в заявку.
Что было в CRM до записи (то, что разобрал сервис или менеджер) сохраняется в журнале
`training_field_log` — по нему сравнивается разбор сервиса с тем, что сказал клиент.

Все адреса — под `/training`, чтобы nginx мог отдать их отдельным логином сотруднику,
не открывая остальной дашборд.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app import training_fields as TF
from app.collector import SynergyClient
from app.config import Settings
from app.crm_write import CrmWriter
from app.db import (judge_screen, log_training_field, save_training_correction, save_training_fields,
                    save_training_order, training_rows)
from app import training_ingest
from app.training_draft import DraftError, make_draft
from app.training_orders import find_order_for_call, resolve_order_input

logger = logging.getLogger(__name__)
router = APIRouter()
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
CRM_ORDER = "https://app.synergycrm.ru/orders/{}"
TAGS = {"акцент", "шум", "роли_перепутаны", "личный_разговор"}
STATUS_RU = {"new": "не начато", "draft": "в работе", "done": "готово", "skip": "не берём"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _base(request: Request) -> str:
    return request.headers.get("x-forwarded-prefix", "").rstrip("/")


def _user(request: Request) -> str:
    """Логин из basic-auth nginx: по нему видно, кто занёс поля. Пароль не читаем."""
    raw = request.headers.get("authorization", "")
    if raw.lower().startswith("basic "):
        try:
            return base64.b64decode(raw[6:]).decode("utf-8", "ignore").split(":", 1)[0]
        except ValueError:
            return ""
    return ""


def _client(settings: Settings) -> SynergyClient:
    return SynergyClient(base_url=settings.synergy_url, token=settings.synergy_api_token, timeout_sec=30.0,
                         min_interval_sec=settings.synergy_min_interval_sec, retries=settings.synergy_retries)


def _draft_text(draft_json: str) -> str:
    """Черновик строками «[мм:сс] роль: текст»: метки нужны, чтобы потом нарезать звук на куски."""
    lines = []
    try:
        segments = json.loads(draft_json or "[]")
    except ValueError:
        segments = []
    for seg in segments:
        moment = int(seg.get("start") or 0)
        lines.append(f"[{moment // 60:02d}:{moment % 60:02d}] {seg.get('role', '')}: {seg.get('text', '')}")
    return "\n".join(lines)


AD_SOURCE = "звонок с рекламы"
AI_KIND = "Создано ИИ"


QUEUE = Path(__file__).resolve().parents[1] / "data" / "fetch_queue"


def _audio_file(settings: Settings, row: Any) -> Path | None:
    for u in (row["audio_uid"], row["call_uid"]):
        if u:
            p = Path(settings.records_dir) / f"{u}.mp3"
            if p.exists():
                return p
    return None


def _audio_state(conn: Any, settings: Settings, row: Any, phone10: str, line10: str = "") -> str:
    """'ok' — запись на сервере; иначе loading / no_record / no_call. Если загрузки ещё нет, ставим её в очередь:
    фоновая служба `record_fetcher.py` (под agent) подхватывает запрос за пару секунд."""
    if _audio_file(settings, row):
        return "ok"
    uid = row["call_uid"]
    done = QUEUE / f"{uid}.done"
    if done.exists():
        try:
            res = json.loads(done.read_text(encoding="utf-8"))
        except ValueError:
            res = {}
        if res.get("state") == "ok":
            conn.execute("UPDATE training_items SET audio_uid = ?, duration_sec = MAX(duration_sec, ?) WHERE call_uid = ?",
                         (res.get("audio_uid"), int(res.get("duration") or 0), uid))
            conn.commit()
            done.unlink(missing_ok=True)
            return "ok"
        if res.get("state") == "no_record":
            return "no_record"
        if time.time() - done.stat().st_mtime < 45:       # «звонок не найден» — через 45 с пробуем снова: он мог ещё идти
            return "no_call"
        done.unlink(missing_ok=True)
    req = QUEUE / f"{uid}.req"
    if not req.exists() and (phone10 or line10) and row["started_at"]:
        try:
            QUEUE.mkdir(parents=True, exist_ok=True)
            # заявку от сервиса заводит разбор уже после разговора: звонок мог начаться за много минут до неё
            window = 2400 if (row["order_kind"] or "") == AI_KIND else 600
            req.write_text(json.dumps({"uid": uid, "phone10": phone10, "created": row["started_at"], "window": window,
                                       "line10": line10}),
                           encoding="utf-8")
            os.chmod(req, 0o664)
        except OSError as exc:
            logger.warning("очередь записей недоступна: %s", exc)
    return "loading"


def _msk_date(text: str) -> str:
    """Дата начала звонка по Москве (в базе время то с +03:00, то в UTC)."""
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")


def _msk_text(text: str) -> str:
    """Время звонка по Москве в виде «ГГГГ-ММ-ДД ЧЧ:ММ» (в базе оно то с +03:00, то в UTC)."""
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return str(text)[:16].replace("T", " ")
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M")


def visible(row: Any, since: str = "") -> bool:
    """В списке обучения остаются только звонки с рекламы, по которым есть заявка, и звонки, по которым
    заявку завёл сам сервис (признак «Создано ИИ»), и только новые — с даты `since` (решения владельца
    24.11.2026)."""
    if not row["order_id"]:
        return False
    if row["source"] != AD_SOURCE and (row["order_kind"] or "") != AI_KIND:
        return False
    return not since or _msk_date(row["started_at"] or "") >= since


def _item_json(row: Any) -> dict[str, Any]:
    return {
        "uid": row["call_uid"], "batch": row["batch"], "source": row["source"], "manager": row["manager"],
        "started": _msk_text(row["started_at"] or ""), "duration": row["duration_sec"],
        "status": row["status"], "status_ru": STATUS_RU.get(row["status"], row["status"]),
        "order_id": row["order_id"] or "", "fields_saved_at": row["fields_saved_at"] or "",
        "fields_author": row["fields_author"] or "",
        "kind": AI_KIND if (row["order_kind"] or "") == AI_KIND else "реклама",
    }


@router.get("/training", response_class=HTMLResponse)
def training_page(request: Request) -> Any:
    fields = [{"key": f.key, "label": f.label, "kind": f.kind, "hint": f.hint, "wide": f.wide,
               "options": TF.options_for(f)} for f in TF.FIELDS]
    zero_ids = [i for i, lab in TF.upsell_nodes().items() if not lab]
    return TEMPLATES.TemplateResponse("training.html", {"request": request, "base": _base(request),
                                                        "fields": fields, "user": _user(request),
                                                        "zero_ids": zero_ids})


# причины, по которым заявка, созданная сервисом, считается ошибочной; под них подставляется этап и причина поражения
ERROR_REASONS = {
    "действующая заявка": ("звонок по уже действующей заявке", "Сделка провалена", "Дубль"),
    "не заявка": ("не заявка: личный разговор, ошиблись номером", "Сделка провалена", "Не целевой звонок"),
    "спам": ("спам, реклама, робот", "Сделка провалена", "СПАМ"),
    "дубль": ("дубль другой заявки", "Сделка провалена", "Дубль"),
    "не наш профиль": ("не наш профиль (кадры, механизация и т. п.)", "Сделка провалена", "Не наш профиль"),
    "другое": ("другое (опишите в комментарии)", "", ""),
}


def _screen(conn: Any, order_id: str, call_uid: str) -> Any:
    """Строка просева, по которому сервис завёл заявку: ищем по заявке, потом по звонку."""
    if order_id:
        row = conn.execute("SELECT call_uid, verdict, verdict_note, verdict_at FROM screens "
                           "WHERE created_order_id = ? LIMIT 1", (order_id,)).fetchone()
        if row:
            return row
    return conn.execute("SELECT call_uid, verdict, verdict_note, verdict_at FROM screens WHERE call_uid = ?",
                        (call_uid,)).fetchone()


@router.get("/training/api/items")
def api_items(request: Request) -> Any:
    since = request.app.state.settings.training_since
    rows = [r for r in training_rows(request.app.state.db) if visible(r, since)]
    items = [_item_json(r) for r in rows]
    for it, r in zip(items, rows):
        it["fields_done"] = bool(r["fields_saved_at"])
        if it["kind"] == AI_KIND:
            sc = _screen(request.app.state.db, r["order_id"], r["call_uid"])
            it["verdict"] = (sc["verdict"] if sc else "") or ""
    items.sort(key=lambda i: i["started"], reverse=True)      # порядок как в CRM: новые сверху; обратный — в интерфейсе
    done_sec = sum(r["duration_sec"] for r in rows if r["status"] == "done")
    return {"items": items, "done_hours": round(done_sec / 3600, 2), "goal_hours": 50,
            "fields_done": sum(1 for r in rows if r["fields_saved_at"])}


def _crm_state(request: Request, order_id: str) -> dict[str, Any]:
    """Заявка в CRM сейчас: её поля в виде строк формы. Ошибку сети возвращаем текстом, не падаем."""
    settings: Settings = request.app.state.settings
    try:
        snap = CrmWriter(_client(settings)).order_snapshot(order_id)
    except Exception as exc:  # noqa: BLE001 - сеть и разбор ответа; страница должна остаться живой
        logger.warning("заявка %s не прочитана: %s", order_id, exc)
        return {"error": f"CRM не ответила: {exc}"}
    return {"order": {"id": snap["id"], "number": snap["number"], "name": snap["name"],
                      "link": CRM_ORDER.format(snap["id"]), "created_at": snap["created_at"]},
            "values": TF.from_crm(snap["customs"], snap["rels"]),
            "phone10": re.sub(r"\D", "", str(snap["customs"].get("custom-276") or ""))[-10:],
            "line10": re.sub(r"\D", "", str(snap["customs"].get("custom-278") or ""))[-10:],
            "transcript_crm": str(snap["customs"].get("custom-30599") or "")[:6000]}


@router.get("/training/api/item/{uid}")
def api_item(request: Request, uid: str) -> Any:
    conn = request.app.state.db
    row = conn.execute("SELECT * FROM training_items WHERE call_uid = ?", (uid,)).fetchone()
    if row is None:
        return JSONResponse({"error": "нет такого звонка"}, status_code=404)
    uid = _attach(conn, request, row)
    row = conn.execute("SELECT * FROM training_items WHERE call_uid = ?", (uid,)).fetchone()
    out = _item_json(row)
    out["text"] = row["corrected_text"] or _draft_text(row["draft_json"])
    out["tags"] = [t for t in (row["tags"] or "").split(",") if t]
    out["has_draft"] = bool(row["corrected_text"]) or (row["draft_json"] or "[]") not in ("[]", "")
    crm = _crm_state(request, row["order_id"]) if row["order_id"] else {}
    phone = crm.get("phone10", "")
    if not phone:
        pr = conn.execute("SELECT client_phone FROM calls WHERE uid = ?", (uid,)).fetchone()
        phone = re.sub(r"\D", "", (pr[0] if pr else "") or "")[-10:]
    out["audio_state"] = _audio_state(conn, request.app.state.settings, row, phone, crm.get("line10", ""))
    out["audio"] = f"{_base(request)}/training/audio/{uid}.mp3" if out["audio_state"] == "ok" else ""
    if out["kind"] == AI_KIND:
        sc = _screen(conn, row["order_id"] or "", uid)
        out["verdict"] = (sc["verdict"] if sc else "") or ""
        out["verdict_note"] = (sc["verdict_note"] if sc else "") or ""
        out["verdict_possible"] = sc is not None
        out["error_reasons"] = [{"key": k, "label": v[0], "stage": v[1], "loss": v[2]} for k, v in ERROR_REASONS.items()]
    if row["order_id"]:
        out.update(crm)
        if not out["text"] and out.get("transcript_crm"):
            # записи или черновика ещё нет: показываем текст, который сервис уже занёс в саму заявку
            out["text"] = re.sub(r"<br\s*/?>", "\n", out["transcript_crm"]).strip()
            out["text_from_crm"] = True
    return out


def _attach(conn: Any, request: Request, row: Any) -> str:
    """Строка-заявка без звонка: пробуем подцепить звонок, если он уже появился в базе."""
    uid = row["call_uid"]
    if not uid.startswith("ord") or not row["order_id"]:
        return uid
    st = _crm_state(request, row["order_id"])
    if "error" in st:
        return uid
    snap_created = (st.get("order") or {}).get("created_at", "")
    phone = ""
    try:
        snap = CrmWriter(_client(request.app.state.settings)).order_snapshot(row["order_id"])
        phone = str(snap["customs"].get("custom-276") or "")
    except Exception:  # noqa: BLE001
        return uid
    return training_ingest.attach_call(conn, uid, phone, snap_created)


class VerdictIn(BaseModel):
    call_uid: str
    verdict: str = ""        # ok — заявка верная, wrong — создана по ошибке, пусто — снять отметку
    reason: str = ""
    note: str = ""


@router.post("/training/api/verdict")
def api_verdict(request: Request, body: VerdictIn) -> Any:
    """Отметка сотрудника: заявка, которую завёл сервис, верная или создана по ошибке.

    Это тот же вердикт, что на странице «Заявки с прослушки»: по нему считается точность сервиса на живом
    потоке. Саму заявку в CRM отметка не закрывает: этап «Сделка провалена» и причину поражения сотрудник
    ставит в форме (страница подставляет их по выбранной причине).
    """
    conn = request.app.state.db
    row = conn.execute("SELECT call_uid, order_id FROM training_items WHERE call_uid = ?", (body.call_uid,)).fetchone()
    if row is None:
        return JSONResponse({"error": "нет такого звонка"}, status_code=404)
    sc = _screen(conn, row["order_id"] or "", body.call_uid)
    if sc is None:
        return {"error": "По этому звонку нет записи просева, отметить нельзя. Сообщите руководителю номер заявки."}
    verdict = body.verdict if body.verdict in ("ok", "wrong") else ""
    if verdict == "wrong" and body.reason not in ERROR_REASONS:
        return {"error": "Выберите причину ошибки."}
    who = (_user(request) or "").strip()
    text = ""
    if verdict == "wrong":
        text = ERROR_REASONS[body.reason][0] + (f": {body.note.strip()}" if body.note.strip() else "")
    if verdict and who:
        text = f"{text} [{who}]".strip()
    judge_screen(conn, sc["call_uid"], verdict, _now(), text)
    conn.commit()
    return {"ok": True, "verdict": verdict, "note": text}


class OrderIn(BaseModel):
    call_uid: str
    text: str = ""


@router.post("/training/api/find-order")
def api_find_order(request: Request, body: OrderIn) -> Any:
    """Найти заявку звонка по телефону и времени. Не нашли — сотрудник укажет номер сам."""
    conn = request.app.state.db
    settings: Settings = request.app.state.settings
    try:
        found = find_order_for_call(conn, _client(settings), body.call_uid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("поиск заявки по звонку %s: %s", body.call_uid, exc)
        return {"error": f"CRM не ответила: {exc}"}
    if not found:
        return {"error": "Заявку по телефону и времени звонка не нашли — введите номер заявки вручную."}
    save_training_order(conn, body.call_uid, found["order_id"])
    conn.commit()
    return {"order_id": found["order_id"], **_crm_state(request, found["order_id"])}


@router.post("/training/api/set-order")
def api_set_order(request: Request, body: OrderIn) -> Any:
    conn = request.app.state.db
    settings: Settings = request.app.state.settings
    try:
        order_id = resolve_order_input(_client(settings), body.text)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"CRM не ответила: {exc}"}
    if not order_id:
        return {"error": "Не нашёл такую заявку. Введите номер вида 110291 или скопируйте адрес карточки заявки."}
    state = _crm_state(request, order_id)
    if "error" in state:
        return state
    save_training_order(conn, body.call_uid, order_id)
    conn.commit()
    return {"order_id": order_id, **state}


class TextIn(BaseModel):
    call_uid: str
    corrected: str = ""
    status: str = "draft"
    tags: list[str] = []


@router.post("/training/api/save-text")
def api_save_text(request: Request, body: TextIn) -> Any:
    conn = request.app.state.db
    status = body.status if body.status in ("done", "draft", "skip") else "draft"
    tags = ",".join(t for t in body.tags if t in TAGS)
    save_training_correction(conn, body.call_uid, body.corrected.strip(), tags, status, _now())
    conn.commit()
    return {"ok": True, "status": status, "status_ru": STATUS_RU[status]}


class FieldsIn(BaseModel):
    call_uid: str
    order_id: str
    values: dict[str, str]
    author: str = ""


@router.post("/training/api/save-fields")
def api_save_fields(request: Request, body: FieldsIn) -> Any:
    """Записать поля в заявку. Сначала перечитываем заявку (чтобы журнал хранил, что было
    в CRM на самом деле), потом пишем, потом читаем ещё раз и сверяем, что CRM приняла."""
    conn = request.app.state.db
    settings: Settings = request.app.state.settings
    author = (_user(request) or body.author or "").strip()[:60]
    before_state = _crm_state(request, body.order_id)
    if "error" in before_state:
        return before_state
    before = before_state["values"]
    customs, relations, errors = TF.to_crm(body.values)
    diff = TF.changed(before, body.values)
    # записываем только изменённое: не трогаем то, что сотрудник не менял
    to_write = {k: v for k, v in customs.items() if any(TF.BY_KEY[key].crm == k for key in diff)}
    rel_write = {k: v for k, v in relations.items() if any(TF.BY_KEY[key].crm == k for key in diff)}
    writer = CrmWriter(_client(settings), apply=settings.training_crm_write)
    ok, why = (True, "") if not to_write and not rel_write else writer.set_order_fields(body.order_id, to_write, rel_write)
    at = _now()
    result: dict[str, Any] = {"errors": errors, "written": [], "failed": [], "unchanged": 0}
    after_values: dict[str, str] = {}
    if ok and (to_write or rel_write):
        after = _crm_state(request, body.order_id)
        after_values = after.get("values", {})
    for key, (old, new) in diff.items():
        f = TF.BY_KEY[key]
        in_payload = (f.crm in to_write) or (f.crm in rel_write)
        applied = bool(in_payload) and ok and TF._same(f, after_values.get(key, "").strip(), new)
        reason = ""
        if not in_payload:
            reason = next((e for e in errors if f"«{f.label}»" in e), "значение не принято")
        elif not ok:
            reason = why
        elif not applied:
            reason = "CRM не сохранила значение (после записи в карточке осталось другое)"
        log_training_field(conn, call_uid=body.call_uid, order_id=body.order_id, author=author, field=key,
                           old_value=old, new_value=new, written=int(applied), error=reason, at=at)
        (result["written"] if applied else result["failed"]).append(
            {"key": key, "label": f.label, "old": TF.describe(f, old), "new": TF.describe(f, new), "reason": reason})
    result["unchanged"] = sum(1 for f in TF.FIELDS if (body.values.get(f.key) or "").strip()) - len(diff)
    saved = {k: (after_values.get(k) if after_values else before.get(k)) or "" for k in before}
    save_training_fields(conn, body.call_uid, body.order_id, json.dumps(saved, ensure_ascii=False), author, at)
    conn.commit()
    result["values"] = after_values or before
    result["at"] = at
    result["crm_write"] = settings.training_crm_write
    return result


@router.post("/training/hook/order")
async def hook_order(request: Request, token: str = "") -> Any:
    """Вебхук Synergy «заявка создана»: достаём номер заявки из любого места тела и заносим её в список.

    Тело может быть JSON или формой, в зависимости от настройки сценария в CRM, поэтому ищем id заявки
    по нескольким ключам. Отвечаем успехом всегда, когда токен верный: на ошибку CRM начнёт повторять запросы.
    """
    settings: Settings = request.app.state.settings
    if not settings.training_hook_token or token != settings.training_hook_token:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        body: Any = await request.json()
    except ValueError:
        body = dict(await request.form())
    order_id = _find_order_id(body)
    if not order_id:
        return {"ok": True, "note": "номер заявки в запросе не найден"}
    try:
        data = _client(settings).get(f"orders/{order_id}")
        res = training_ingest.ingest_item(request.app.state.db, data["data"], settings.training_since)
    except Exception as exc:  # noqa: BLE001
        logger.warning("вебхук: заявка %s не обработана: %s", order_id, exc)
        return {"ok": True, "note": "заявка будет добавлена опросом"}
    return {"ok": True, "order_id": order_id, "result": res}


def _find_order_id(body: Any) -> str:
    keys = ("order_id", "orderId", "entity_id", "object_id", "id", "record_id")
    if isinstance(body, dict):
        for k in keys:
            v = body.get(k)
            if isinstance(v, (str, int)) and re.fullmatch(r"\d{5,8}", str(v)):
                return str(v)
        for v in body.values():
            found = _find_order_id(v)
            if found:
                return found
    elif isinstance(body, list):
        for v in body:
            found = _find_order_id(v)
            if found:
                return found
    return ""


@router.get("/training/audio/{uid}.mp3")
def audio(request: Request, uid: str) -> Any:
    row = request.app.state.db.execute("SELECT call_uid, audio_uid FROM training_items WHERE call_uid = ?", (uid,)).fetchone()
    path = _audio_file(request.app.state.settings, row) if row else None
    if path is None:
        legacy = Path(request.app.state.settings.records_dir) / f"{uid}.mp3"
        path = legacy if legacy.exists() else None
    if path is None:
        return HTMLResponse("Запись ещё не скачана", status_code=404)
    return FileResponse(path, media_type="audio/mpeg")


@router.post("/training/api/draft")
def api_draft(request: Request, body: OrderIn) -> Any:
    """Мгновенный черновик расшифровки на офисной видеокарте (десятки секунд на звонок, а не минуты порции)."""
    conn = request.app.state.db
    settings: Settings = request.app.state.settings
    row = conn.execute("SELECT * FROM training_items WHERE call_uid = ?", (body.call_uid,)).fetchone()
    if row is None:
        return JSONResponse({"error": "нет такого звонка"}, status_code=404)
    if row["corrected_text"] or (row["draft_json"] or "[]") not in ("[]", ""):
        return {"text": row["corrected_text"] or _draft_text(row["draft_json"])}
    path = _audio_file(settings, row)
    if path is None:
        return {"error": "Записи ещё нет."}
    try:
        segments = make_draft(path, row["direction"] or "in", settings.office_asr_url, settings.office_asr_token)
    except DraftError as exc:
        logger.warning("черновик %s: %s", body.call_uid, exc)
        return {"error": str(exc)}
    conn.execute("UPDATE training_items SET draft_json = ? WHERE call_uid = ?",
                 (json.dumps(segments, ensure_ascii=False), body.call_uid))
    conn.commit()
    return {"text": _draft_text(json.dumps(segments)) or "[неразборчиво]"}
