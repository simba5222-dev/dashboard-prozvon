#!/usr/bin/env python
"""Справочники CRM для страницы обучения (под claude): типы транспорта, этапы заявки, причины поражения,
узлы дерева «Допродажа». Результат — data/training/crm_refs.json; страница читает его, а не ходит в CRM.

    sudo -u claude .venv/bin/python scripts/training_refs.py

Запускать после правки справочников в CRM (новая причина поражения, новый этап, новый тип техники).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.collector import SynergyClient  # noqa: E402
from app.config import Settings  # noqa: E402

UPSELL_FIELD = "235"


def _all(client: SynergyClient, path: str) -> list[dict]:
    out, page = [], 1
    while True:
        data = client.get(path, per_page=100, page=page)
        out += data.get("data") or []
        if page >= (data.get("meta") or {}).get("page-count", 1):
            return out
        page += 1


def _flatten(nodes: list[dict], trail: list[str], out: list[dict]) -> None:
    for n in nodes:
        path = trail + [n["name"]]
        out.append({"id": n["id"], "path": " › ".join(path)})
        _flatten(n.get("childs") or [], path, out)


def main() -> int:
    s = Settings()
    c = SynergyClient(base_url=s.synergy_url, token=s.synergy_api_token, timeout_sec=30.0,
                      min_interval_sec=s.synergy_min_interval_sec, retries=s.synergy_retries)
    refs: dict = {}
    refs["transport-type"] = {"type": "transport-types",
                              "map": {x["attributes"]["name"]: x["id"] for x in _all(c, "transport-types")}}
    stages = sorted(_all(c, "order-stages"), key=lambda x: x["attributes"].get("position") or 0)
    refs["stage"] = {"type": "order-stages", "map": {x["attributes"]["name"].strip(): x["id"] for x in stages},
                     "kinds": {x["attributes"]["name"].strip(): x["attributes"].get("kind") or "" for x in stages}}
    reasons = _all(c, "order-loss-reasons")
    refs["loss-reason"] = {"type": "order-loss-reasons",
                           "map": {x["attributes"]["name"]: x["id"] for x in reasons if x["attributes"]["name"] != "-"},
                           "none_id": next((x["id"] for x in reasons if x["attributes"]["name"] == "-"), "")}
    tree = c.get(f"custom-fields/{UPSELL_FIELD}")["data"]["attributes"]["tree-options"]
    flat: list[dict] = []
    _flatten(tree, [], flat)
    refs["upsell"] = {"nodes": flat}
    out = Path(s.db_path).parent / "training" / "crm_refs.json"
    out.write_text(json.dumps(refs, ensure_ascii=False), encoding="utf-8")
    os.chmod(out, 0o664)
    print(f"типов транспорта {len(refs['transport-type']['map'])}, этапов {len(refs['stage']['map'])}, "
          f"причин поражения {len(refs['loss-reason']['map'])}, узлов допродажи {len(flat)} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
