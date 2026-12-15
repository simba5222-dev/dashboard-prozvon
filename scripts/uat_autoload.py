#!/usr/bin/env python
"""Автозагрузка сделок на страницу «УАТ-Тест» (08.12.2026): закрытые периоды сами попадают в тест, вручную добавлять не нужно.

    .venv/bin/python scripts/uat_autoload.py --dry                  показать, что добавилось бы
    .venv/bin/python scripts/uat_autoload.py --since 2026-11-27     разовая добивка за период (Б)
    .venv/bin/python scripts/uat_autoload.py                        рабочий запуск таймера (А), --since по умолчанию 3 дня назад

Берём ВСЕ сделки, созданные с --since, и сверх того сделки на этапах «Период закрыт» (173) и «Работа завершена» (6523), правленные с --since, которых ещё нет в `uat_deals`.
У «Работа завершена» 55 тысяч сделок, а наши пересчёты платежей двигают дату правки старых, поэтому для неё ещё и дата конца
работ не старше --since минус 7 дней. Не больше --limit сделок за запуск (лимит запросов Synergy общий с боевыми службами).
В CRM ничего не пишет, только читает; доли у новых сделок ставит сам load_deal (1,00 ответственному).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import uat_test  # noqa: E402
from app.config import Settings  # noqa: E402

STAGES = {"173": "Период закрыт", "6523": "Работа завершена", "new": "создана"}
END_FIELD = "custom-11913"


def candidates(cl, stage: str, since: str, max_pages: int = 8) -> list[dict]:
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        r = cl.get(f"deal-stages/{stage}/deals", sort="-updated-at", **({"page[number]": page} if page > 1 else {}))
        rows = r.get("data") or []
        if not rows:
            break
        stop = False
        for d in rows:
            a = d.get("attributes") or {}
            if str(a.get("updated-at") or "")[:10] < since:
                stop = True
                break
            end = a.get("customs", {}).get(END_FIELD)
            end = str(end[0] if isinstance(end, list) and end else end or "")[:10]
            if stage == "6523":
                old = (datetime.strptime(since, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
                if not end or end < old:
                    continue
            out.append({"id": str(d["id"]), "number": a.get("number"), "stage": stage, "end": end})
        if stop:
            break
    return out


def created_candidates(cl, since: str, max_pages: int = 40) -> list[dict]:
    """Каждая сделка, созданная в CRM с --since (решение владельца 08.12.2026: в дашборде должны быть все новые сделки)."""
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        r = cl.get("deals", sort="-created-at", per_page=50, **({"page": page} if page > 1 else {}))
        rows = r.get("data") or []
        if not rows:
            break
        stop = False
        for d in rows:
            a = d.get("attributes") or {}
            if str(a.get("created-at") or "")[:10] < since:
                stop = True
                break
            out.append({"id": str(d["id"]), "number": a.get("number"), "stage": "new", "end": ""})
        if stop:
            break
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=(date.today() - timedelta(days=3)).isoformat())
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = Settings()
    conn = uat_test._db(s)
    cl = uat_test._client(s)
    have = {r[0]: json.loads(r[1]).get("stage", "") for r in conn.execute("SELECT deal_id, data FROM uat_deals")}
    found, seen = [], set()
    for c in created_candidates(cl, a.since) + [c for st in ("173", "6523") for c in candidates(cl, st, a.since)]:
        # сделка, загруженная при создании, потом дошла до «Период закрыт»/«Работа завершена»: перечитываем, чтобы этап в тесте не устарел
        stale = c["id"] in have and c["stage"] in ("173", "6523") and have[c["id"]] != c["stage"]
        if (c["id"] not in have or stale) and c["id"] not in seen:
            seen.add(c["id"])
            found.append(c)
    print(f"кандидатов новых: {len(found)} (в тесте уже {len(have)}), с {a.since}")
    for c in found[:60]:
        print(f"  №{c['number']} id {c['id']} {'создана' if c['stage']=='new' else 'этап «'+STAGES[c['stage']]+'»'}, конец работ {c['end'] or '—'}")
    if a.dry:
        return 0
    done, bad = [], []
    for c in found[:a.limit]:
        try:
            done.append(uat_test.load_deal(cl, conn, c["id"])["number"])
        except Exception as e:  # noqa: BLE001
            bad.append(f"{c['id']}: {str(e)[:80]}")
    if done:
        uat_test._log(conn, "автозагрузка", "загружены сделки", None, done)
        conn.commit()
    print(f"добавлено {len(done)}: {done}; ошибок {len(bad)}: {bad}; осталось на следующий запуск: {max(0, len(found) - a.limit)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
