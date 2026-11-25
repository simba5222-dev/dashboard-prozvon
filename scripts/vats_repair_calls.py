#!/usr/bin/env python
"""Исправить звонки из Synergy по истории ВАТС (под claude): длительность, ссылка на запись, номер нашей линии.

    sudo -u claude .venv/bin/python scripts/vats_repair_calls.py data/vats_recent.json [--apply]

Звонок из Synergy сопоставляется со звонком ВАТС по телефону клиента, направлению и времени (±2 минуты).
Заполняем только пустое и увеличиваем длительность; ничего не уменьшаем и не стираем. Старые значения
пишем в data/reports/calls_repair_<дата>.json — по ним можно откатить.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402


def ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def main() -> int:
    apply = "--apply" in sys.argv
    src = Path(sys.argv[1])
    settings = Settings()
    rows = json.loads(src.read_text(encoding="utf-8"))
    conn = sqlite3.connect(settings.db_path, timeout=60)
    conn.row_factory = sqlite3.Row
    first = min(ts(v["start"]) for v in rows) - 86400 if rows else 0
    day0 = datetime.fromtimestamp(first, timezone.utc).strftime("%Y-%m-%d")
    syn: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in conn.execute("SELECT uid, direction, client_phone, started_at, duration_sec, record_url, diversion FROM calls "
                          "WHERE local_date >= ?", (day0,)):
        if r["uid"].isdigit():
            syn.setdefault((r["direction"], r["client_phone"][-10:]), []).append(r)
    used: set[str] = set()
    backup, changed = [], 0
    for v in sorted(rows, key=lambda x: x["start"]):
        d = "out" if v["type"] == "out" else "in"
        t = ts(v["start"])
        cands = [s for s in syn.get((d, v["client"][-10:]), []) if s["uid"] not in used
                 and abs(datetime.fromisoformat(s["started_at"]).timestamp() - t) <= 120]
        if not cands:
            continue
        s = min(cands, key=lambda s: abs(datetime.fromisoformat(s["started_at"]).timestamp() - t))
        used.add(s["uid"])
        dur = max(int(v.get("duration") or 0), int(s["duration_sec"] or 0))
        rec = s["record_url"] or v.get("record")
        div = (s["diversion"] or "").strip() or (str(v.get("diversion") or "") if d == "in" else "")
        if dur != (s["duration_sec"] or 0) or rec != s["record_url"] or div != (s["diversion"] or ""):
            backup.append(dict(s))
            changed += 1
            if apply:
                conn.execute("UPDATE calls SET duration_sec = ?, record_url = ?, diversion = ? WHERE uid = ?",
                             (dur, rec, div or None, s["uid"]))
    if apply:
        conn.commit()
        if backup:
            out = Path(settings.db_path).parent / "reports" / f"calls_repair_{datetime.now().strftime('%Y%m%d_%H%M')}.json"
            out.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
    print(f"звонков ВАТС {len(rows)}, исправлено в базе {changed}{'' if apply else ' (пробный прогон)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
