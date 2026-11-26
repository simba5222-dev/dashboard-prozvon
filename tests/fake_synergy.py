"""Имитация Synergy для проверки денежной логики без записи в боевую CRM (26.11.2026).

Повторяет правила, на которых мы уже обожглись (память `project-payments-from-1c`):
- сделка платежа должна совпадать со сделкой счёта (иначе 422);
- «сделка» и «счёт» одним запросом платежу не ставятся (422);
- счёту с платежами по другой сделке сменить сделку нельзя (422);
- вложенные списки отдаются страницами не больше `per_page` (по умолчанию 50) — без `page[number]` видна только первая.
Любую операцию можно «сломать» через `fail`, чтобы проверить откаты.
"""
from __future__ import annotations

import itertools
from typing import Any, Callable

import httpx


def status_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "http://fake")
    return httpx.HTTPStatusError(f"{code}", request=req, response=httpx.Response(code, request=req))


class FakeSynergy:
    _base = "http://fake"
    _headers: dict = {}

    def __init__(self) -> None:
        self.payments: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.deals: dict[str, dict] = {}
        self.log: list[tuple] = []
        self.fail: Callable[[str, str, Any], None] | None = None   # (операция, путь, тело) → бросает исключение
        self.deleted: list[str] = []
        self._ids = itertools.count(1000)
        self._deal_ids = itertools.count(8000)
        self.lock_field: str | None = None        # поле «запрет редактирования»: пока оно заполнено, смена этапа даёт 403
        self.companies: dict[str, dict] = {}
        self.users: dict[str, dict] = {}
        self.links: dict[str, dict[str, list]] = {}      # name → {deal_id: [ресурсы]}: performers, transports, orders, deals, documents

    # --- наполнение ----------------------------------------------------------------------------------------------
    def add_deal(self, did: str, number: int = 1, customs: dict | None = None, rel: dict | None = None, description: str = "") -> None:
        self.deals[did] = {"attributes": {"number": number, "customs": dict(customs or {}), "description": description}, "rel": dict(rel or {})}

    def link(self, name: str, deal: str, *items: dict) -> None:
        self.links.setdefault(name, {}).setdefault(deal, []).extend(items)

    def _deal_json(self, did: str, include: str = "") -> dict:
        """Как настоящая Synergy: у связи `data` есть только если связь запрошена в `include`, иначе только ссылки (проверено 26.11.2026)."""
        d = self.deals[did]
        wanted = {x.strip() for x in (include or "").split(",") if x.strip()}
        types = {"stage": "deal-stages", "status": "deal-statuses", "company": "companies", "contact": "contacts", "responsible": "users",
                 "source": "sources", "stage-category": "deal-stage-categories", "transport-type": "transport-types", "org-detail": "org-details"}
        rel = {k: ({"data": ({"type": types.get(k, k), "id": v} if v else None)} if k in wanted else {"links": {"related": f"/deals/{did}/{k}"}})
               for k, v in d.get("rel", {}).items()}
        return {"id": did, "type": "deals", "attributes": {**d["attributes"], "customs": dict(d["attributes"].get("customs") or {})}, "relationships": rel}

    def add_payment(self, pid: str, amount: float, *, status: str = "not_executed", direction: str = "income", deal: str | None = None,
                    number: int = 1, description: str = "", invoice: str | None = None) -> None:
        self.payments[pid] = {"attributes": {"amount": amount, "status": status, "direction": direction, "number": number,
                                             "description": description, "purpose": "Оплата по счёту", "payment-type": "non_cash",
                                             "operation-created-at": "2026-11-20T10:00:00.000+03:00",
                                             "operation-accounted-at": "2026-11-20T10:00:00.000+03:00"},
                              "rel": {"deal": deal, "invoice": invoice, "payer": "P1", "payer-bank-detail": "PB1",
                                      "receiver": "R1", "receiver-bank-detail": "RB1"}}

    def add_invoice(self, iid: str, *, deal: str | None = None, amount: float = 100000.0, number: str = "СКБП-000001") -> None:
        self.invoices[iid] = {"attributes": {"number": number, "amount": amount, "purpose": "x", "status": "not_paid"}, "deal": deal}

    # --- чтение ---------------------------------------------------------------------------------------------------
    def _pay_json(self, pid: str) -> dict:
        p = self.payments[pid]
        rel = {k: {"data": ({"id": v} if v else None)} for k, v in p["rel"].items()}
        return {"id": pid, "type": "invoice-payments", "attributes": dict(p["attributes"]), "relationships": rel}

    def get(self, path: str, **params: Any) -> dict:
        self._maybe_fail("GET", path, params)
        self.log.append(("GET", path))
        parts = path.strip("/").split("/")
        if parts[0] == "invoice-payments" and len(parts) == 2:
            if parts[1] not in self.payments:
                raise status_error(404)
            return {"data": self._pay_json(parts[1])}
        if parts[0] == "invoice-payments" and len(parts) == 1:
            ids = sorted(self.payments, key=lambda i: int(i) if str(i).isdigit() else 0, reverse=True)
            return {"data": [self._pay_json(i) for i in ids[: int(params.get("per_page", 50))]]}
        if parts[0] == "invoices" and len(parts) == 2:
            if parts[1] not in self.invoices:
                raise status_error(404)
            inv = self.invoices[parts[1]]
            return {"data": {"id": parts[1], "attributes": dict(inv["attributes"]),
                             "relationships": {"deal": {"data": ({"id": inv["deal"]} if inv["deal"] else None)}}}}
        if parts[0] == "deals" and len(parts) == 2:
            if parts[1] not in self.deals:
                raise status_error(404)
            return {"data": self._deal_json(parts[1], params.get("include", ""))}
        if parts[0] == "deals" and len(parts) == 3 and parts[2] == "companies":
            c = self.deals[parts[1]].get("rel", {}).get("company")
            return {"data": [{"id": c, "type": "companies", "attributes": self.companies[c]}] if c else []}
        if parts[0] == "deals" and len(parts) == 3 and parts[2] in ("performers", "transports", "orders", "documents", "deals"):
            return {"data": list(self.links.get(parts[2], {}).get(parts[1], [])), "included": []}
        if parts[0] == "companies" and len(parts) == 2:
            return {"data": {"id": parts[1], "attributes": self.companies[parts[1]]}}
        if parts[0] == "users" and len(parts) == 2:
            return {"data": {"id": parts[1], "attributes": self.users[parts[1]]}}
        if parts[0] == "deal-stages" and len(parts) == 3:
            ids = [i for i, d in self.deals.items() if d.get("rel", {}).get("stage") == parts[1]]
            return {"data": [{"id": i} for i in ids], "meta": {"record-count": len(ids)}}
        if parts[0] == "deals" and len(parts) == 3 and parts[2] == "invoice-payments":
            rows = [self._pay_json(i) for i, p in self.payments.items() if p["rel"]["deal"] == parts[1]]
            size = min(int(params.get("per_page", 50)), 50)
            page = int(params.get("page[number]", 1))
            return {"data": rows[(page - 1) * size: page * size], "meta": {"record-count": len(rows)}}
        raise AssertionError(f"FakeSynergy.get: путь не поддержан {path}")

    # --- запись ---------------------------------------------------------------------------------------------------
    def patch(self, path: str, payload: dict) -> dict:
        self._maybe_fail("PATCH", path, payload)
        self.log.append(("PATCH", path, payload))
        parts = path.strip("/").split("/")
        if parts[0] == "deals" and len(parts) == 4 and parts[2] == "relationships":      # PATCH deals/{id}/relationships/{имя}: тело — ссылка или null
            if self.lock_field and self.deals[parts[1]]["attributes"].get("customs", {}).get(self.lock_field):
                raise status_error(403)
            ref = payload["data"]
            self.deals[parts[1]].setdefault("rel", {})[parts[3]] = ref["id"] if isinstance(ref, dict) else None
            return {}
        data = payload["data"]
        attrs, rel = data.get("attributes") or {}, data.get("relationships") or {}
        if parts[0] == "invoice-payments":
            p = self.payments.get(parts[1])
            if p is None:
                raise status_error(404)
            if (rel.get("deal") or {}).get("data") and (rel.get("invoice") or {}).get("data"):
                raise status_error(422)      # поставить сделку и счёт одним запросом нельзя (снять обоих можно)
            new_deal = p["rel"]["deal"]
            if "deal" in rel:
                d = (rel["deal"] or {}).get("data")
                new_deal = d["id"] if d else None
            if "invoice" in rel:
                d = (rel["invoice"] or {}).get("data")
                if d:
                    inv = self.invoices.get(d["id"])
                    if inv is None or (inv["deal"] or None) != (new_deal or None):
                        raise status_error(422)   # сделка платежа должна совпадать со сделкой счёта
                p["rel"]["invoice"] = d["id"] if d else None
            if "deal" in rel:
                if p["rel"]["invoice"] and new_deal != self.invoices[p["rel"]["invoice"]]["deal"]:
                    p["rel"]["invoice"] = None   # Synergy сама отвязывает счёт чужой сделки
                p["rel"]["deal"] = new_deal
            p["attributes"].update(attrs)
            return {"data": self._pay_json(parts[1])}
        if parts[0] == "invoices":
            inv = self.invoices.get(parts[1])
            if inv is None:
                raise status_error(404)
            if "deal" in rel:
                d = (rel["deal"] or {}).get("data")
                new = d["id"] if d else None
                linked = {p["rel"]["deal"] for p in self.payments.values() if p["rel"]["invoice"] == parts[1]}
                if linked and linked != {new}:
                    raise status_error(422)
                inv["deal"] = new
            inv["attributes"].update(attrs)
            return {"data": {"id": parts[1]}}
        if parts[0] == "deals":
            deal = self.deals.setdefault(parts[1], {"attributes": {"customs": {}}, "rel": {}})
            for k, v in (attrs.get("customs") or {}).items():
                if v is None or v == [] or v == "":
                    deal["attributes"].setdefault("customs", {}).pop(k, None)
                else:
                    deal["attributes"].setdefault("customs", {})[k] = v
            return {"data": {"id": parts[1]}}
        raise AssertionError(f"FakeSynergy.patch: путь не поддержан {path}")

    def post(self, path: str, payload: dict) -> dict:
        """Связи «многие ко многим» (соисполнители, транспорт, заявки, связанные сделки)."""
        self._maybe_fail("POST", path, payload)
        self.log.append(("POST", path, payload))
        parts = path.strip("/").split("/")
        assert parts[0] == "deals" and len(parts) == 4 and parts[2] == "relationships", path
        for item in payload["data"]:
            self.links.setdefault(parts[3], {}).setdefault(parts[1], []).append({"type": item["type"], "id": item["id"], "attributes": {}})
        return {}

    def post_once(self, path: str, payload: dict) -> dict:
        self._maybe_fail("POST", path, payload)
        self.log.append(("POST", path, payload))
        if path == "deals":
            did = str(next(self._deal_ids))
            body = payload["data"]
            rel = {k: ((v or {}).get("data") or {}).get("id") for k, v in (body.get("relationships") or {}).items()}
            self.deals[did] = {"attributes": {"number": 70000 + int(did) - 8000, "customs": dict(body["attributes"].get("customs") or {}), "description": ""}, "rel": rel}
            return {"data": {"id": did, "attributes": {"number": self.deals[did]["attributes"]["number"]}}}
        assert path == "invoice-payments"
        d = payload["data"]
        rel = {k: ((v or {}).get("data") or {}).get("id") for k, v in (d.get("relationships") or {}).items()}
        if rel.get("deal") and rel.get("invoice"):
            raise status_error(422)
        pid = str(next(self._ids))
        self.payments[pid] = {"attributes": dict(d["attributes"], number=int(pid)), "rel": {
            "deal": rel.get("deal"), "invoice": rel.get("invoice"), "payer": rel.get("payer"), "payer-bank-detail": rel.get("payer-bank-detail"),
            "receiver": rel.get("receiver"), "receiver-bank-detail": rel.get("receiver-bank-detail")}}
        return {"data": {"id": pid}}

    def delete(self, path: str) -> int:
        self._maybe_fail("DELETE", path, None)
        pid = path.strip("/").split("/")[-1]
        self.deleted.append(pid)
        return 204 if self.payments.pop(pid, None) is not None else 404

    def _maybe_fail(self, op: str, path: str, body: Any) -> None:
        if self.fail:
            self.fail(op, path, body)

    def _wait(self) -> None:
        pass
