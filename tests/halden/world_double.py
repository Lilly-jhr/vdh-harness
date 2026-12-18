"""In-memory Halden Trail world 2.0.0 for tests: real tool names and shapes, idempotency, caps, faults."""

from __future__ import annotations

import copy
import itertools
from typing import Any

from harness.world.client import WorldError

S = {"type": "string"}
I = {"type": "integer"}  # noqa: E741
B = {"type": "boolean"}
KEY = {"idempotency_key": S}


def _schema(**props: Any) -> dict:
    return {"type": "object", "properties": props}


SCHEMAS = {
    "helpdesk_get_ticket": _schema(ticket_id=S),
    "helpdesk_reply": _schema(text=S, ticket_id=S, **KEY),
    "helpdesk_note": _schema(text=S, ticket_id=S, **KEY),
    "helpdesk_set_ticket_status": _schema(
        status={"type": "string", "enum": ["open", "waiting_on_customer", "with_person", "solved"]}, ticket_id=S, **KEY
    ),
    "helpdesk_customer_returns": _schema(days=I, customer=S),
    "payments_get_order": _schema(order_id=S),
    "payments_find_orders": _schema(query=S),
    "payments_refund_line": _schema(amount=I, reason=S, line_id=S, order_id=S, **KEY),
    "payments_credit_line": _schema(amount=I, reason=S, line_id=S, customer=S, order_id=S, **KEY),
    "payments_exchange": _schema(sku=S, line_id=S, order_id=S, **KEY),
    "payments_replacement": _schema(line_id=S, order_id=S, **KEY),
    "payments_label": _schema(free=B, line_id=S, order_id=S, **KEY),
    "teamchat_request_approval": _schema(amount=I, reason=S, channel=S, subject=S, **KEY),
    "teamchat_post": _schema(text=S, channel=S, **KEY),
    "teamchat_get_approval": _schema(approval_id=S),
    "policy_list": _schema(),
    "policy_read": _schema(page_id=S),
}


def cust(email: str) -> str:
    return "C-" + email.split("@")[0]


class WorldDouble:
    def __init__(self, tools: dict[str, dict] | None = None):
        self.schemas = copy.deepcopy(tools or SCHEMAS)
        self.tickets: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.returns: dict[str, int] = {}  # customer id -> returns in the window
        self.out_of_stock: set[str] = set()
        self.faults: dict[str, int] = {}  # tool -> number of 503s still to raise
        self.calls: list[tuple[str, dict]] = []
        self.effects: list[tuple[str, dict]] = []
        self.keys: dict[str, Any] = {}
        self.status: dict[str, str] = {}
        self.replies: dict[str, list[str]] = {}
        self.notes: dict[str, list[str]] = {}
        self.approvals: dict[str, dict] = {}
        self._ids = itertools.count(1)

    async def list_tools(self) -> list[dict]:
        return [{"name": n, "inputSchema": s} for n, s in self.schemas.items()]

    def writes(self, tool: str) -> list[dict]:
        return [a for t, a in self.effects if t == tool]

    async def call(self, tool: str, args: dict | None = None) -> Any:
        args = dict(args or {})
        self.calls.append((tool, args))
        if tool not in self.schemas:
            raise WorldError(tool, "tool_not_allowed")
        props = set(self.schemas[tool].get("properties") or {})
        if props and set(args) - props:
            raise WorldError(tool, f"invalid arguments: {sorted(set(args) - props)}")
        if self.faults.get(tool):
            self.faults[tool] -= 1
            raise WorldError(tool, "HTTP 503 service unavailable", retryable=True)
        k = args.get("idempotency_key")
        if k is not None and k in self.keys:
            return self.keys[k]
        res = getattr(self, "_" + tool)(**args)
        if k is not None:
            self.keys[k] = res
            self.effects.append((tool, args))
        return res

    # ---------------------------------------------------------------- help desk ---------------
    def _helpdesk_get_ticket(self, ticket_id):
        if ticket_id not in self.tickets:
            raise WorldError("helpdesk_get_ticket", "ticket_not_found")
        return copy.deepcopy(self.tickets[ticket_id])

    def _helpdesk_reply(self, text, ticket_id, idempotency_key=None):
        self.replies.setdefault(ticket_id, []).append(text)
        return {"ok": True}

    def _helpdesk_note(self, text, ticket_id, idempotency_key=None):
        self.notes.setdefault(ticket_id, []).append(text)
        return {"ok": True}

    def _helpdesk_set_ticket_status(self, status, ticket_id, idempotency_key=None):
        if status not in ("open", "waiting_on_customer", "with_person", "solved"):
            raise WorldError("helpdesk_set_ticket_status", "invalid_status")
        self.status[ticket_id] = status
        return {"ok": True, "status": status}

    def _helpdesk_set_status(self, status, ticket_id, idempotency_key=None):  # contract-check world
        self.status[ticket_id] = status
        return {"ok": True, "status": status}

    def _helpdesk_customer_returns(self, customer, days=90):
        n = self.returns.get(customer, 0)
        return {"customer": customer, "days": days, "returns": [{"return_id": f"rt-{i}"} for i in range(n)]}

    # ---------------------------------------------------------------- payments ----------------
    def _payments_get_order(self, order_id):
        if order_id not in self.orders:
            raise WorldError("payments_get_order", "order_not_found")
        o = copy.deepcopy(self.orders[order_id])
        for ln in [*o["lines"], o["shipping"]] if o.get("shipping") else o["lines"]:
            ln["remaining"] = ln["paid"] - ln["refunded"] - ln["credited"]
        return o

    def _payments_find_orders(self, query):
        q = query.lower()
        return {"order_ids": [o["order_id"] for o in self.orders.values() if q in (o["email"], o["customer"])]}

    def _any_line(self, order_id, line_id):
        o = self.orders[order_id]
        lines = [*o["lines"], *([o["shipping"]] if o.get("shipping") else [])]
        for ln in lines:
            if ln["line_id"] == line_id:
                return ln
        raise WorldError("payments", "line_not_found")

    def _payments_refund_line(self, amount, reason, line_id, order_id, idempotency_key=None):
        ln = self._any_line(order_id, line_id)
        if amount > ln["paid"] - ln["refunded"] - ln["credited"]:
            raise WorldError("payments_refund_line", "exceeds_remaining")
        ln["refunded"] += amount
        return {"refund_id": f"rf-{next(self._ids)}", "amount": amount, "status": "pending"}

    def _payments_credit_line(self, amount, reason, line_id, order_id, customer=None, idempotency_key=None):
        ln = self._any_line(order_id, line_id)
        if amount > ln["paid"] - ln["refunded"] - ln["credited"]:
            raise WorldError("payments_credit_line", "exceeds_remaining")
        ln["credited"] += amount
        return {"credit_id": f"cr-{next(self._ids)}", "amount": amount, "customer": customer}

    def _payments_exchange(self, line_id, order_id, sku=None, idempotency_key=None):
        return {"exchange_id": f"ex-{next(self._ids)}", "sku": sku}

    def _payments_replacement(self, line_id, order_id, idempotency_key=None):
        if line_id in self.out_of_stock:
            raise WorldError("payments_replacement", "out_of_stock")
        return {"replacement_id": f"rp-{next(self._ids)}", "status": "placed"}

    def _payments_label(self, line_id, order_id, free=False, idempotency_key=None):
        return {"label_id": f"lb-{next(self._ids)}", "free": free}

    # ---------------------------------------------------------------- team chat ---------------
    def _teamchat_request_approval(self, amount, reason, channel, subject, idempotency_key=None):
        if channel != "refund-approvals":
            raise WorldError("teamchat_request_approval", "channel_unknown")
        aid = f"ap-{next(self._ids)}"
        self.approvals[aid] = {"amount": amount, "channel": channel, "subject": subject, "status": "requested"}
        return {"approval_id": aid, "status": "requested"}

    def _teamchat_post(self, text, channel, idempotency_key=None):
        return {"ok": True}

    def _teamchat_get_approval(self, approval_id):
        return {"approval_id": approval_id, **self.approvals.get(approval_id, {})}

    # ---------------------------------------------------------------- fixtures ----------------
    def add_order(self, oid, email, delivered, lines, *, gift=False, shipping=0, dispute=False):
        """``lines``: [{id, name, price_paid_cents, final_sale?, kit_parts?: [{name, list_price_cents}]}]."""
        real = []
        for ln in lines:
            real.append(
                {
                    "line_id": ln["id"],
                    "name": ln["name"],
                    "sku": f"SKU-{ln['id']}",
                    "paid": ln["price_paid_cents"],
                    "list_price": ln.get("list_price_cents", ln["price_paid_cents"]),
                    "final_sale": ln.get("final_sale", False),
                    "refunded": ln.get("refunded_cents", 0),
                    "credited": 0,
                    "kit_parts": [
                        {"sku": f"P-{i}", "name": p["name"], "list_price": p["list_price_cents"]}
                        for i, p in enumerate(ln.get("kit_parts", []))
                    ],
                }
            )
        self.orders[oid] = {
            "order_id": oid,
            "customer": cust(email),
            "email": email,
            "gift": gift,
            "delivered_at": delivered,
            "dispute_open": dispute,
            "lines": real,
            "shipping": {"line_id": f"SHIP-{oid}", "kind": "shipping", "paid": shipping, "refunded": 0, "credited": 0}
            if shipping
            else None,
        }

    def add_ticket(self, tid, body, email, created_at, order_id=None):
        self.tickets[tid] = {
            "ticket_id": tid,
            "ticket": {
                "id": tid,
                "subject": "Return request",
                "text": "",
                "customer": cust(email),
                "email": email,
                "created_at": created_at,
                "status": "open",
            },
            "text": body,
            "replies": [],
            "merged_into": None,
        }
