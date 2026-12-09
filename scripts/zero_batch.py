#!/usr/bin/env python
"""Массовая запись 0 в «Сумму платежей» (custom-30778) живым сделкам без платежей — ночью, порциями, с продолжением.

Зачем: пустая «Сумма платежей» даёт в CRM «Остаток руб З» = +Сумма З вместо −Сумма З (см. app/debt_status.py);
долг по наработке при этом не ставится. Решение владельца 10.12.2026: проставить 0 везде, где нужно.

Что берём (чтобы не наставить ложных долгов — после нуля отрицательный остаток даёт «ДОЛГ !!!»):
  • этапы «Новый» (119), «Работаем» (15770), «Пауза» (120); закрытые, КОРЗИНУ, отменённые и выигранные/проигранные НЕ трогаем;
  • созданные за последние --max-age-days (по умолчанию 180) дней: старые «Новые» годами висят мусором;
  • «Сумма З» > 0, «Сумма платежей» пуста, не архив 1С («1С … стр.»), не archived/discarded/finished;
  • перед записью — свежее чтение сделки и проверка, что платежей по ней нет (иначе сумму посчитает sync_deal_payments).

Состояние в data/zero_batch/: state.json, candidates.jsonl (кого нашли), done.jsonl (кому записали или пропустили).
Прогоны:
    scripts/zero_batch.py --night-only --minutes 8       по таймеру: собрать список (до конца), потом писать порциями
    scripts/zero_batch.py --status                       сколько найдено/записано/осталось
В 06:xx один раз за сутки шлёт владельцу в MAX итог (и «готово», когда очередь пуста).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.collector import SynergyClient  # noqa: E402
from app.config import Settings  # noqa: E402

DIR = ROOT / "data" / "zero_batch"
STATE, CANDS, DONE = DIR / "state.json", DIR / "candidates.jsonl", DIR / "done.jsonl"
PAID, SUM = "custom-30778", "custom-11983"
ACTIVE = {"119", "15770", "120"}
ARCHIVE = re.compile(r"^\s*1С\s+\S+\s+стр\.", re.I)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def is_candidate(deal: dict, stage_id: str, now: datetime, max_age_days: int) -> bool:
    a = deal["attributes"]
    cu = a.get("customs") or {}
    if stage_id not in ACTIVE or a.get("archived-at") or a.get("discarded-at") or a.get("finished-at"):
        return False
    if ARCHIVE.match(a.get("name") or "") or cu.get(PAID) not in (None, ""):
        return False
    if not (_num(cu.get(SUM)) or 0) > 0:
        return False
    try:
        created = datetime.fromisoformat(str(a.get("created-at")))
    except ValueError:
        return False
    return now - created <= timedelta(days=max_age_days)


def load_state() -> dict:
    DIR.mkdir(parents=True, exist_ok=True)
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"page": 1, "collected": False, "reported": ""}


def save_state(st: dict) -> None:
    STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []


def get_retry(cl, path: str, **kw):
    """GET с паузой на 429 (общий лимит аккаунта): до трёх дополнительных попыток по минуте."""
    for i in range(4):
        try:
            return cl.get(path, **kw)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429 or i == 3:
                raise
            time.sleep(60)


def collect(cl, st: dict, deadline: float, max_age: int) -> None:
    now = datetime.now().astimezone()
    cutoff = now - timedelta(days=max_age)
    while time.time() < deadline and not st["collected"]:
        r = get_retry(cl, "deals", per_page=50, sort="-created-at", include="stage", **{"page[number]": st["page"]})
        rows = r.get("data") or []
        found, old = [], False
        for x in rows:
            sid = str((((x.get("relationships") or {}).get("stage") or {}).get("data") or {}).get("id") or "")
            try:
                if datetime.fromisoformat(str(x["attributes"].get("created-at"))) < cutoff:
                    old = True
            except ValueError:
                pass
            if is_candidate(x, sid, now, max_age):
                found.append({"id": str(x["id"]), "number": x["attributes"].get("number"), "stage": sid, "sum": (x["attributes"].get("customs") or {}).get(SUM)})
        if found:
            with CANDS.open("a", encoding="utf-8") as f:
                f.writelines(json.dumps(c, ensure_ascii=False) + "\n" for c in found)
        st["page"] += 1
        if len(rows) < 50 or old:
            st["collected"] = True
        save_state(st)


def write_batch(cl, st: dict, deadline: float, pause: float) -> dict:
    done_ids = {d["id"] for d in lines(DONE)}
    todo = [c for c in lines(CANDS) if c["id"] not in done_ids]
    res = {"written": 0, "skipped": 0, "failed": 0}
    now = datetime.now().astimezone()
    for c in todo:
        if time.time() >= deadline:
            break
        did, outcome = c["id"], "written"
        try:
            d = get_retry(cl, f"deals/{did}", include="stage")["data"]
            sid = str((((d.get("relationships") or {}).get("stage") or {}).get("data") or {}).get("id") or "")
            if not is_candidate(d, sid, now, 10 ** 6):
                outcome = "skipped"          # уже заполнили / ушла с живых этапов
            elif get_retry(cl, f"deals/{did}/invoice-payments", per_page=1).get("data"):
                outcome = "skipped"          # платежи есть — посчитает sync_deal_payments
            else:
                cl.patch(f"deals/{did}", {"data": {"type": "deals", "id": did, "attributes": {"customs": {PAID: 0}}}})
        except Exception as exc:  # noqa: BLE001
            res["failed"] += 1
            print(f"ОШИБКА сделка {did}: {exc}", flush=True)
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                break
            continue
        with DONE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": did, "number": c.get("number"), "outcome": outcome, "ts": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")
        res["written" if outcome == "written" else "skipped"] += 1
        time.sleep(pause)   # не заваливаем вебхуки «сделка изменена» и лимит Synergy
    return res


def status() -> dict:
    cands, done = lines(CANDS), lines(DONE)
    did = {d["id"] for d in done}
    st = load_state()
    return {"найдено": len(cands), "записано": sum(1 for d in done if d["outcome"] == "written"),
            "пропущено": sum(1 for d in done if d["outcome"] == "skipped"), "осталось": sum(1 for c in cands if c["id"] not in did),
            "список собран": st["collected"], "страница": st["page"]}


def report(s: Settings, text: str) -> None:
    from app.invoice_request import CA_BUNDLE
    if s.max_token and s.period_notify_user:
        httpx.post(f"{s.max_api.rstrip('/')}/messages", params={"user_id": s.period_notify_user}, json={"text": text},
                   headers={"Authorization": s.max_token}, timeout=30, verify=str(CA_BUNDLE) if CA_BUNDLE.exists() else True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minutes", type=float, default=8.0, help="сколько работать за один запуск")
    ap.add_argument("--max-age-days", type=int, default=180)
    ap.add_argument("--pause", type=float, default=1.5, help="пауза между записями, секунд")
    ap.add_argument("--night-only", action="store_true", help="работать только с 00:00 до 06:00 (время сервера)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--collect-only", action="store_true", help="только собрать список (чтение), ничего не записывать")
    args = ap.parse_args()
    if args.status:
        print(json.dumps(status(), ensure_ascii=False))
        return 0
    s = Settings()
    now = datetime.now()
    st = load_state()
    if args.night_only and not (0 <= now.hour < 6):
        if now.hour == 6 and st.get("reported") != now.strftime("%Y-%m-%d"):
            sx = status()
            report(s, "🌙 Ночная запись нулей в «Сумму платежей»: " + ", ".join(f"{k} {v}" for k, v in sx.items())
                   + ("\nГотово: очередь пуста." if sx["список собран"] and sx["осталось"] == 0 else "\nПродолжится следующей ночью."))
            st["reported"] = now.strftime("%Y-%m-%d")
            save_state(st)
        return 0
    cl = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=60.0,
                       min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)
    deadline = time.time() + args.minutes * 60
    if not st["collected"]:
        collect(cl, st, deadline, args.max_age_days)
    r = write_batch(cl, st, deadline, args.pause) if st["collected"] and not args.collect_only else {"written": 0, "skipped": 0, "failed": 0}
    print(json.dumps({"запуск": r, **status()}, ensure_ascii=False), flush=True)
    return 1 if r["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
