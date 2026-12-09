#!/usr/bin/env python
"""Ежедневный план прозвона для «Тёплого прозвона» (Ткачевин и Кудрин): по 60 контактов с шпаргалками к 8:30.

    sudo -u claude .venv/bin/python scripts/call_plan_daily.py              сухой прогон: списки и шпаргалки, в CRM не пишет
    sudo -u claude .venv/bin/python scripts/call_plan_daily.py --apply      то же + запись в карточки Synergy + сообщение владельцу
    ... --date 2026-12-09 --force                                           за другой день / пересобрать, если уже собирали

Решение владельца 08.12.2026: каждый рабочий день у каждого по 60 контактов, шпаргалки готовы к 8:30 утра.
Порядок (Ткачевин первым — Кудрин берёт контакты, которых у него нет):
  1. остаток вчерашнего списка (с кем не было разговора от 20 с с прошлого рабочего дня) + новые из пула до 60;
  2. шпаргалки к новым контактам (платно: один вызов Claude на контакт, готовые не пересчитываются);
  3. запись «План звонка» + «Шпаргалка» + «Кто звонит» в карточки (только с --apply);
  4. итог владельцу в группу MAX «Личный помощник».
Выходные пропускаем (код 0). Один день — одна сборка: если `day_plan_ГГГГММДД.json` уже есть с нужным числом контактов, выходим.
Закончился пул (меньше 60) — сообщаем владельцу, список остаётся короче.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
DATA = ROOT / "data" / "call_plan"
PY = sys.executable
SIZE = 60
MANAGERS = [  # порядок важен: Ткачевин первым
    {"who": "Ткачевин", "name": "Михаил", "dir": DATA, "next": "call_plan_tkachevin_next.py"},
    {"who": "Кудрин", "name": "Иван", "dir": DATA / "kudrin", "next": "call_plan_kudrin_next.py"},
]


def prev_workday(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def run(args: list[str]) -> str:
    r = subprocess.run([PY, *args], cwd=ROOT, capture_output=True, text=True, timeout=1800)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode:
        raise RuntimeError(f"{' '.join(args[:2])}: код {r.returncode}\n{out[-800:]}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    day = date.fromisoformat(a.date)
    if day.weekday() >= 5:
        print("выходной — план не собираем")
        return 0
    since = prev_workday(day).isoformat()
    ds = f"{day:%Y%m%d}"
    report: list[str] = []
    problems: list[str] = []
    for m in MANAGERS:
        d: Path = m["dir"]
        marker = d / f"day_plan_{ds}.json"
        top_f = d / "top.json"
        try:
            prev = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else []
            done = len(prev) >= SIZE and all(str(x.get("status", "")).startswith(("записано", "уже записано")) for x in prev)   # сухой прогон «собранным» не считается
        except Exception:  # noqa: BLE001
            done = False
        if done and not a.force:
            print(f"{m['who']}: план на {day:%d.%m} уже собран — пропуск")
            report.append(f"{m['who']}: уже собран")
            continue
        try:
            if top_f.exists() and not (d / f"top_{ds}.json").exists():
                shutil.copyfile(top_f, d / f"top_prev_{since.replace('-', '')}.json")   # вчерашний список — в историю (по нему исключаются повторы)
            nxt = ["scripts/" + m["next"], "--since", since, "--size", str(SIZE), "--validate"]
            if m["who"] == "Кудрин":
                nxt += ["--date", day.isoformat()]
            print(run(nxt))
            if m["who"] == "Ткачевин":
                shutil.copyfile(top_f, d / f"top_{ds}.json")
            sheets = ["scripts/call_plan_sheets.py", "--manager", "--name", m["name"]]
            if m["who"] == "Кудрин":
                sheets += ["--top", str(top_f), "--out", str(d / "sheets_mgr.json")]
            print(run(sheets))
            day_args = ["scripts/call_plan_day.py", "--date", day.isoformat(), "--who", m["who"]]
            if m["who"] == "Кудрин":
                day_args += ["--dir", "kudrin"]
            if a.apply:
                day_args.append("--apply")
            out = run(day_args)
            print(out)
            top = json.loads(top_f.read_text(encoding="utf-8"))
            plan = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else []
            bad = [] if not a.apply else [x for x in plan if not str(x.get("status", "")).startswith(("записано", "уже записано", "записать"))]
            line = f"{m['who']}: {len(top)} контактов, шпаргалок {sum(1 for x in plan if x.get('sheet'))}"
            if a.apply:
                line += f", в карточки записано {len(plan) - len(bad)}"
            if len(top) < SIZE:
                problems.append(f"{m['who']}: в списке только {len(top)} из {SIZE} — подходящие контакты в пуле закончились")
            if bad:
                problems.append(f"{m['who']}: не записано {len(bad)} (напр. №{bad[0].get('n')}: {bad[0].get('status')})")
            report.append(line)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{m['who']}: сбой — {str(exc)[:300]}")
            report.append(f"{m['who']}: НЕ СОБРАН")
    mode = "" if a.apply else " (сухой прогон, в CRM не записано)"
    text = f"📞 План прозвона на {day:%d.%m.%Y}{mode}\n" + "\n".join(f"• {x}" for x in report)
    if problems:
        text += "\n\n⚠️ Проверить:\n" + "\n".join(f"• {x}" for x in problems)
    print(text)
    if a.apply:
        try:
            from call_plan_evening import send
            send(text)
        except Exception as exc:  # noqa: BLE001
            print(f"сообщение владельцу не ушло: {exc}")
            return 1
    return 1 if any("сбой" in p for p in problems) else 0


if __name__ == "__main__":
    raise SystemExit(main())
