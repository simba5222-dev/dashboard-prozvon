#!/usr/bin/env python
"""Список «не звонить» для плана прозвона: компании, которые не попадают в план Ткачевина (кроме ЦЗ из «Списка ЦЗ»).

    .venv/bin/python -I scripts/call_plan_exclude.py list
    .venv/bin/python -I scripts/call_plan_exclude.py add "Название для себя" --inn 7814715762 --name "автолайн"
    .venv/bin/python -I scripts/call_plan_exclude.py remove "часть названия записи"

--name — регулярное выражение по названию компании (без учёта регистра); --inn можно несколько раз.
Файл data/call_plan/exclude.json. Изменения подхватываются при следующей сборке плана.
"""
import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

F = Path(__file__).resolve().parents[1] / "data" / "call_plan" / "exclude.json"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["list", "add", "remove"])
    ap.add_argument("label", nargs="?")
    ap.add_argument("--inn", action="append", default=[])
    ap.add_argument("--name", action="append", default=[])
    a = ap.parse_args()
    data = json.loads(F.read_text(encoding="utf-8")) if F.exists() else []
    if a.cmd == "list":
        for i, e in enumerate(data, 1):
            print(f"{i}. {e['label']} | ИНН: {', '.join(e.get('inn') or []) or '—'} | по названию: {', '.join(e.get('name_regex') or []) or '—'} | с {e.get('added', '')}")
    elif a.cmd == "add":
        if not a.label or not (a.inn or a.name):
            print("нужно название записи и хотя бы --inn или --name")
            return 1
        for r in a.name:
            re.compile(r)
        data.append({"label": a.label, "inn": [re.sub(r"\D", "", x) for x in a.inn], "name_regex": [x.lower() for x in a.name], "added": date.today().isoformat()})
        F.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print("добавлено:", a.label)
    else:
        keep = [e for e in data if (a.label or "").lower() not in e["label"].lower()]
        F.write_text(json.dumps(keep, ensure_ascii=False, indent=1), encoding="utf-8")
        print("удалено записей:", len(data) - len(keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
