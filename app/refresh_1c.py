"""Кнопка «Обновить из 1С» на страницах «Платежи» и «Счета» (с 11.12.2026): запускает вручную те же скрипты, что и таймеры
finance-invoices (10 мин) и finance-payments (30 мин), чтобы помощник не ждал, пока счёт, созданный в 1С, доедет до дашборда.
Работает только там, где лежат офисные скрипты (сервер «офис»); в Амстердаме кнопка честно отвечает, что обновление идёт таймером."""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)
router = APIRouter()

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "office_local"
STEPS = [("счета", "pull_1c_invoices_local.sh"), ("платежи", "pull_1c_payments_local.sh")]
LOCK = "/tmp/finance-1c.lock"      # тот же замок, что у таймеров: ручной запуск не пересекается с автоматическим
_state: dict = {"running": False, "started": 0.0, "finished": 0.0, "ok": None, "step": "", "error": "", "by": ""}
_mu = threading.Lock()


def _work(settings) -> None:
    err = ""
    try:
        for title, script in STEPS:
            _state["step"] = title
            r = subprocess.run(["/usr/bin/flock", "-w", "600", LOCK, str(SCRIPTS / script)], capture_output=True, text=True, timeout=1500)
            if r.returncode != 0:
                err = f"{title}: {(r.stdout + r.stderr).strip()[-300:] or 'код ' + str(r.returncode)}"
                break
        if not err:      # свежее из CRM — в копию страницы сразу, а не через очередной круг фонового потока
            from app import payments_ui as pu
            _state["step"] = "обновляю страницу"
            conn, cl = pu._db(settings), pu._client(settings)
            with pu._lock:
                pu.sync_payments(cl, conn)
                pu.sync_invoices(cl, conn)
    except Exception as exc:   # noqa: BLE001
        err = str(exc)[:300]
    logger.info("обновление из 1С вручную (%s): %s", _state["by"], err or "готово")
    with _mu:
        _state.update(running=False, finished=time.time(), ok=not err, step="", error=err)


@router.post("/payments/api/refresh-1c")
async def refresh_1c(request: Request):
    if not (SCRIPTS / STEPS[0][1]).exists():
        return JSONResponse({"error": "На этом сервере обновление идёт только по таймеру (раз в 10 минут). Кнопка работает на сервере «офис»."}, status_code=409)
    try:
        body = await request.json()
    except Exception:   # noqa: BLE001
        body = {}
    with _mu:
        if _state["running"]:
            return {"running": True, "started": _state["started"], "step": _state["step"]}
        _state.update(running=True, started=time.time(), ok=None, error="", step=STEPS[0][0], by=str((body or {}).get("user") or "")[:60])
    threading.Thread(target=_work, args=(request.app.state.settings,), daemon=True, name="refresh-1c").start()
    return {"running": True, "started": _state["started"], "step": _state["step"]}


@router.get("/payments/api/refresh-1c")
def refresh_1c_status():
    return dict(_state)
