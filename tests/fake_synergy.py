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

    # --- наполнение ----------------------------------------------------------------------------------------------
    def add_deal(self, did: str, number: int = 1) -> None:
        self.deals[did] = {"attributes": {"number": number, "customs": {}}}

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
            deal = self.deals.setdefault(parts[1], {"attributes": {"customs": {}}})
            deal["attributes"].setdefault("customs", {}).update(attrs.get("customs") or {})
            return {"data": {"id": parts[1]}}
        raise AssertionError(f"FakeSynergy.patch: путь не поддержан {path}")

    def post_once(self, path: str, payload: dict) -> dict:
        self._maybe_fail("POST", path, payload)
        self.log.append(("POST", path, payload))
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
