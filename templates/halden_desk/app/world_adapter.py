"""The ONLY module that knows world tool names, argument names and response shapes.

Pinned to the Halden Trail world 2.0.0 (world viewer + Factory contract v1 guide), with the
contract-check world's names as fallbacks. Tool names are resolved against ``tools/list`` (fetched
once per process); arguments are mapped onto each tool's declared input properties. Money is US
cents (minor units). Channel names never carry a leading ``#``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from app.model import KitPart, Line, Order, Ticket
from app.policy import parse_day
from harness.world.client import WorldError

log = logging.getLogger("halden.world")


class Client(Protocol):
    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any: ...
    async def list_tools(self) -> list[dict[str, Any]]: ...


class ToolMissing(RuntimeError):
    pass


# first name = Halden world viewer, then the guide's names, then the contract-check world's
TOOLS: dict[str, list[str]] = {
    "get_ticket": ["helpdesk_get_ticket"],
    "reply": ["helpdesk_reply"],
    "note": ["helpdesk_note"],
    "set_status": ["helpdesk_set_ticket_status", "helpdesk_set_status"],
    "customer_returns": ["helpdesk_customer_returns"],
    "get_order": ["payments_get_order", "payments_get"],
    "find_orders": ["payments_find_orders"],
    "refund": ["payments_refund_line", "payments_refund"],
    "credit": ["payments_credit_line", "payments_credit", "payments_issue_credit"],
    "exchange": ["payments_exchange"],
    "replacement": ["payments_replacement"],
    "label": ["payments_label"],
    "request_approval": ["teamchat_request_approval"],
    "post": ["teamchat_post"],
}

SYN: dict[str, list[str]] = {
    "order_id": ["order_id", "order"],
    "line_id": ["line_id", "line"],
    "sku": ["sku"],
    "amount": ["amount", "amount_cents", "cents"],
    "ticket_id": ["ticket_id", "ticket"],
    "text": ["text", "body", "message"],
    "status": ["status"],
    "channel": ["channel"],
    "subject": ["subject"],
    "reason": ["reason"],
    "customer": ["customer", "customer_id"],
    "query": ["query", "email", "q"],
    "days": ["days"],
    "free": ["free"],
    "idempotency_key": ["idempotency_key"],
}

STATUS_SYN = {
    "waiting_on_customer": ["waiting_on_customer", "pending"],
    "with_person": ["with_person", "open", "pending"],
    "solved": ["solved", "closed"],
}

SHIPPING_WORDS = ("shipping", "ship", "delivery_fee", "postage")


def to_cents(v: Any, key: str = "", units: str = "minor") -> int | None:
    if v is None or isinstance(v, bool):
        return None
    k = key.lower()
    if isinstance(v, dict):
        for kk in ("cents", "amount_cents", "minor", "amount", "value", "paid"):
            if kk in v:
                return to_cents(v[kk], kk, units)
        return None
    if isinstance(v, int):
        return v * 100 if (units == "major" or "dollar" in k) else v
    if isinstance(v, float):
        if "cent" in k or (units == "minor" and v.is_integer() and "dollar" not in k):
            return round(v)
        return int((Decimal(str(v)) * 100).quantize(Decimal(1)))
    s = str(v).strip().replace("$", "").replace(",", "").replace("USD", "").strip()
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if "cent" in k:
        return int(d)
    if "." in s or units == "major" or "dollar" in k:
        return int((d * 100).quantize(Decimal(1)))
    return int(d)


def _first(d: Any, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default


def _money(d: dict, keys: tuple[str, ...], units: str) -> int | None:
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            c = to_cents(d[k], k, units)
            if c is not None:
                return c
    return None


def _open_envelope(tool: str, res: Any) -> Any:
    """Sim Hours wraps tool results: {"ok": true, "data": {"status": "ok", "replayed": bool, "response": {...}}}.

    Return the inner response; a refusal (ok false, or a non-ok data.status) raises WorldError so the
    desk's error paths (exceeds_remaining, out_of_stock, outages) see it like any other tool error.
    """
    if not (isinstance(res, dict) and "ok" in res and ("data" in res or "error" in res)):
        return res
    data = res.get("data")
    if res.get("ok") is False or (
        isinstance(data, dict) and str(data.get("status", "ok")).lower() not in ("ok", "success", "accepted", "done")
    ):
        err = res.get("error") or (data.get("error") if isinstance(data, dict) else None) or data
        text = json.dumps(err, default=str) if not isinstance(err, str) else err
        retry = any(s in text.lower() for s in ("503", "unavailable", "timeout", "outage", "try again", "429"))
        raise WorldError(tool, text[:500], retryable=retry, data=err)
    if isinstance(data, dict) and "response" in data:
        return data["response"]
    return data if data is not None else res


def _unwrap(res: Any, *keys: str) -> Any:
    if isinstance(res, dict):
        for k in keys:
            if isinstance(res.get(k), dict):
                return res[k]
    return res


def _truthy(v: Any) -> bool:
    if isinstance(v, dict):
        return str(v.get("status", "open")).lower() in ("open", "active", "pending", "true")
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "open", "active", "1", "pending")
    return bool(v)


def _id_of(v: Any) -> str | None:
    if isinstance(v, dict):
        v = _first(v, "customer_id", "id")
    if v is None or v == "" or isinstance(v, bool):
        return None
    s = str(v)
    return None if "@" in s else s


def _channel(name: str) -> str:
    return name.lstrip("#").strip()


class WorldAdapter:
    def __init__(
        self, client: Client, *, money_units: str = "minor", on_call: Callable[[dict[str, Any]], None] | None = None
    ):
        self.client = client
        self.units = money_units
        self.on_call = on_call or (lambda rec: None)
        self._schemas: dict[str, dict] | None = None

    # ------------------------------------------------------------------ plumbing --------------
    async def schemas(self) -> dict[str, dict]:
        if self._schemas is None:
            try:
                tools = await self.client.list_tools()
                self._schemas = {t["name"]: t.get("inputSchema") or t.get("input_schema") or {} for t in tools}
            except Exception as e:
                log.warning("tools/list failed: %s", e)
                return {}
        return self._schemas

    async def has(self, op: str) -> bool:
        s = await self.schemas()
        return not s or any(t in s for t in TOOLS[op])

    async def _resolve(self, op: str) -> tuple[str, dict]:
        s = await self.schemas()
        for t in TOOLS[op]:
            if t in s:
                return t, s[t]
        if s:
            raise ToolMissing(f"no world tool for {op} (tried {TOOLS[op]})")
        return TOOLS[op][0], {}

    def _map_args(self, schema: dict, sem: dict[str, Any]) -> dict[str, Any]:
        props: dict = (schema or {}).get("properties") or {}
        if not props:
            return {k: v for k, v in sem.items() if v is not None}
        out: dict[str, Any] = {}
        used: set[str] = set()
        for p, spec in props.items():
            pl = p.lower()
            for sk, syns in SYN.items():
                if sk in used or sem.get(sk) is None:
                    continue
                if pl == sk or pl in syns:
                    val = sem[sk]
                    if sk == "status":
                        val = self._status_value(val, spec or {})
                    out[p] = val
                    used.add(sk)
                    break
        return out

    @staticmethod
    def _status_value(want: str, spec: dict) -> str:
        enum = spec.get("enum")
        if not enum:
            return want
        for cand in STATUS_SYN.get(want, [want]):
            if cand in enum:
                return cand
        return want

    async def _call(self, op: str, sem: dict[str, Any]) -> Any:
        tool, schema = await self._resolve(op)
        args = self._map_args(schema, sem)
        rec: dict[str, Any] = {"op": op, "tool": tool, "args": args}
        try:
            res = await self.client.call(tool, args)
        except Exception as e:
            rec["error"] = f"{type(e).__name__}: {e}"[:500]
            self.on_call(rec)
            raise
        rec["result"] = res
        self.on_call(rec)
        return _open_envelope(tool, res)

    async def takes(self, op: str, *props: str) -> bool:
        _tool, schema = await self._resolve(op)
        have = {p.lower() for p in ((schema or {}).get("properties") or {})}
        return bool(have & set(props))

    # ------------------------------------------------------------------ help desk -------------
    async def get_ticket(self, ticket_id: str) -> Ticket:
        return self.parse_ticket(await self._call("get_ticket", {"ticket_id": ticket_id}), ticket_id)

    def parse_ticket(self, res: Any, ticket_id: str | None = None) -> Ticket:
        """``helpdesk_get_ticket`` → {ticket_id, ticket, text, replies, merged_into}.

        The customer's message is the TOP-LEVEL ``text`` (routine tickets keep ``ticket.text`` empty).
        """
        top = res if isinstance(res, dict) else {}
        d = top.get("ticket") if isinstance(top.get("ticket"), dict) else top
        parts = [str(_first(d, "subject", "title", default="") or "")]
        body = top.get("text") if isinstance(top.get("text"), str) and top.get("text").strip() else None
        if body is None:
            body = _first(d, "text", "body", "message", "description", "content")
        if body:
            parts.append(str(body))
        cust = _first(d, "customer", "customer_id", "requester")
        email = _first(d, "customer_email", "email", "requester_email", "from_email", "from")
        if email is None and isinstance(cust, dict):
            email = _first(cust, "email")
        elif email is None and isinstance(cust, str) and "@" in cust:
            email = cust
        order_ref = _first(d, "order_id", "order_number", "order")
        if isinstance(order_ref, dict):
            order_ref = _first(order_ref, "id", "order_id", "number")
        return Ticket(
            id=str(_first(top, "ticket_id", default=None) or _first(d, "id", "ticket_id", default=ticket_id or "")),
            text="\n".join(p for p in parts if p).strip(),
            customer_email=str(email).strip().lower() if email else None,
            created_at=_first(d, "created_at", "created", "opened_at", "submitted_at"),
            order_ref=str(order_ref) if order_ref else None,
            raw=top,
            customer_id=_id_of(cust),
        )

    async def reply(self, ticket_id: str, text: str, key: str) -> Any:
        return await self._call("reply", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def note(self, ticket_id: str, text: str, key: str) -> Any:
        if not await self.has("note"):
            return None
        return await self._call("note", {"ticket_id": ticket_id, "text": text, "idempotency_key": key})

    async def set_status(self, ticket_id: str, status: str, key: str) -> Any:
        return await self._call("set_status", {"ticket_id": ticket_id, "status": status, "idempotency_key": key})

    async def customer_returns(self, customer: str, days: int = 90) -> int | None:
        """Returns by this customer (customer id) in the last ``days`` days."""
        if not await self.has("customer_returns"):
            return None
        res = await self._call("customer_returns", {"customer": customer, "days": days})
        if isinstance(res, int):
            return res
        if isinstance(res, list):
            return len(res)
        if isinstance(res, dict):
            n = _first(res, "count", "total", "returns_count", "n")
            if isinstance(n, int):
                return n
            lst = _first(res, "returns", "items", "results")
            if isinstance(lst, list):
                return len(lst)
        return None

    # ------------------------------------------------------------------ payments --------------
    async def get_order(self, order_id: str) -> Order:
        return self.parse_order(await self._call("get_order", {"order_id": order_id}), order_id)

    def _parse_line(self, lr: dict, i: int) -> Line:
        u = self.units
        price = (
            _money(
                lr,
                (
                    "paid",
                    "price_paid",
                    "paid_cents",
                    "price_paid_cents",
                    "amount_paid",
                    "price_cents",
                    "price",
                    "amount",
                ),
                u,
            )
            or 0
        )
        refunded = _money(lr, ("refunded", "refunded_cents", "amount_refunded"), u) or 0
        credited = _money(lr, ("credited", "credited_cents"), u) or 0
        remaining = _money(lr, ("remaining", "remaining_cents", "remaining_paid", "remaining_paid_cents"), u)
        used = max(0, price - remaining) if remaining is not None else refunded + credited
        parts = []
        for pr in _first(lr, "kit_parts", "parts", "components", default=[]) or []:
            if isinstance(pr, dict):
                parts.append(
                    KitPart(
                        name=str(_first(pr, "name", "title", "product", "sku", default="part")),
                        list_cents=_money(pr, ("list_price", "list_price_cents", "list_cents", "price"), u) or 0,
                        id=str(_first(pr, "sku", "id", "part_id", default="")) or None,
                    )
                )
        return Line(
            id=str(_first(lr, "line_id", "id", default=f"line-{i + 1}")),
            name=str(_first(lr, "name", "title", "product", "description", "item", "sku", default="item")),
            price_cents=price,
            final_sale=_truthy(_first(lr, "final_sale", "is_final_sale", default=False)),
            refunded_cents=used,
            kit_parts=[p for p in parts if p.list_cents > 0],
            sku=str(_first(lr, "sku", default="")) or None,
        )

    @staticmethod
    def _is_shipping(lr: dict) -> bool:
        kind = str(_first(lr, "kind", "type", "line_type", default="")).lower()
        if kind in SHIPPING_WORDS or lr.get("shipping") is True or lr.get("is_shipping") is True:
            return True
        name = str(_first(lr, "line_id", "id", "name", default="")).lower()
        return name.startswith(("ship", "shipping")) or name == "delivery"

    def parse_order(self, res: Any, order_id: str | None = None) -> Order:
        d = _unwrap(res, "order", "data")
        if not isinstance(d, dict):
            raise ValueError(f"unreadable order: {str(res)[:200]}")
        u = self.units
        cust = d.get("customer")
        email = _first(d, "customer_email", "email", "buyer_email")
        if email is None and isinstance(cust, dict):
            email = cust.get("email")
        elif email is None and isinstance(cust, str) and "@" in cust:
            email = cust
        lines: list[Line] = []
        ship_line: Line | None = None
        raw_lines = _first(d, "lines", "items", "line_items", default=[]) or []
        if isinstance(raw_lines, dict):  # the Halden world keys lines by line id: {"L1": {...}}
            raw_lines = [
                ({"line_id": k, **v} if isinstance(v, dict) and "line_id" not in v else v) for k, v in raw_lines.items()
            ]
        for i, lr in enumerate(raw_lines):
            if not isinstance(lr, dict):
                continue
            if self._is_shipping(lr):
                ship_line = self._parse_line(lr, i)
            else:
                lines.append(self._parse_line(lr, i))
        ship_raw = _first(d, "shipping_line", "shipping")
        if ship_line is None and isinstance(ship_raw, dict):
            ship_line = self._parse_line(ship_raw, 0)
            ship_line.id = str(_first(ship_raw, "line_id", "id", default="shipping"))
        if ship_line is not None:
            shipping_cents, shipping_id = ship_line.remaining_cents, ship_line.id
        else:
            shipping_cents = _money(d, ("shipping_fee", "shipping_fee_cents", "shipping_cents", "shipping"), u) or 0
            shipping_id = None
        if not lines:  # order-level payments service (contract-check world): one synthetic line
            paid = _money(d, ("paid", "paid_cents", "amount_paid", "total_paid", "total", "amount"), u) or 0
            refunded = (_money(d, ("refunded", "refunded_cents"), u) or 0) + (_money(d, ("credited",), u) or 0)
            remaining = _money(d, ("remaining", "remaining_cents"), u)
            if remaining is not None:
                refunded = max(0, paid - remaining)
            lines.append(
                Line(
                    id="order",
                    name=str(_first(d, "item", "product", "description", default="order")),
                    price_cents=paid,
                    refunded_cents=refunded,
                )
            )
        return Order(
            id=str(_first(d, "order_id", "id", "number", default=order_id or "")),
            email=str(email).strip().lower() if email else None,
            gift=_truthy(_first(d, "gift", "is_gift", "gift_order", default=False)),
            delivered_on=parse_day(
                _first(d, "delivered_at", "delivered_on", "delivery_date", "delivered", "delivered_date")
            ),
            shipping_cents=shipping_cents,
            dispute_open=_truthy(
                _first(d, "dispute_open", "open_dispute", "has_open_dispute", "dispute", default=False)
            ),
            lines=lines,
            raw=d,
            customer_id=_id_of(_first(d, "customer_id", "customer")),
            shipping_line_id=shipping_id,
        )

    async def find_orders(self, query: str) -> list[str]:
        """Order ids for a customer id or an email address."""
        if not await self.has("find_orders"):
            return []
        res = await self._call("find_orders", {"query": query})
        items = res
        if isinstance(res, dict):
            items = _first(res, "order_ids", "orders", "results", "ids", "items", default=[])
        out = []
        for it in items or []:
            if isinstance(it, dict):
                oid = _first(it, "order_id", "id", "number")
                if oid:
                    out.append(str(oid))
            elif it:
                out.append(str(it))
        return out

    async def refund(self, order_id: str, line_id: str | None, amount: int, reason: str, key: str) -> Any:
        return await self._call(
            "refund",
            {"order_id": order_id, "line_id": line_id, "amount": amount, "reason": reason, "idempotency_key": key},
        )

    async def credit(
        self, order_id: str, line_id: str | None, amount: int, reason: str, key: str, customer: str | None = None
    ) -> Any:
        return await self._call(
            "credit",
            {
                "order_id": order_id,
                "line_id": line_id,
                "amount": amount,
                "reason": reason,
                "customer": customer,
                "idempotency_key": key,
            },
        )

    async def refund_takes_line(self, op: str = "refund") -> bool:
        return await self.takes(op, *SYN["line_id"])

    async def exchange(self, order_id: str, line_id: str | None, sku: str | None, key: str) -> Any:
        return await self._call(
            "exchange", {"order_id": order_id, "line_id": line_id, "sku": sku, "idempotency_key": key}
        )

    async def replacement(self, order_id: str, line_id: str | None, key: str) -> bool:
        """True if a replacement was placed; False if out of stock."""
        from harness.world.client import WorldError

        try:
            res = await self._call("replacement", {"order_id": order_id, "line_id": line_id, "idempotency_key": key})
        except WorldError as e:
            if "stock" in str(e).lower():
                return False
            raise
        if isinstance(res, dict):
            st = str(_first(res, "status", "result", "error", "code", default="")).lower()
            if res.get("out_of_stock") is True or res.get("in_stock") is False or "stock" in st:
                return False
        return not (isinstance(res, str) and "stock" in res.lower())

    async def label(self, order_id: str, line_id: str | None, free: bool, key: str) -> Any:
        if not await self.has("label"):
            return None
        return await self._call(
            "label", {"order_id": order_id, "line_id": line_id, "free": free, "idempotency_key": key}
        )

    # ------------------------------------------------------------------ team chat -------------
    async def request_approval(self, amount: int, reason: str, channel: str, subject: str, key: str) -> str:
        res = await self._call(
            "request_approval",
            {
                "amount": amount,
                "reason": reason,
                "channel": _channel(channel),
                "subject": subject,
                "idempotency_key": key,
            },
        )
        if isinstance(res, dict):
            a = _first(res, "approval_id", "id")
            if a is None and isinstance(res.get("approval"), dict):
                a = _first(res["approval"], "approval_id", "id")
            if a is not None:
                return str(a)
        if isinstance(res, str | int):
            return str(res)
        raise ValueError(f"no approval id in {str(res)[:200]}")

    async def post(self, channel: str, text: str, key: str) -> Any:
        return await self._call("post", {"channel": _channel(channel), "text": text, "idempotency_key": key})


def parse_approval_event(payload: dict) -> tuple[str | None, str | None, str | None]:
    """(event id, approval_id, decision approved|rejected) from an approval.decided webhook payload.

    The event id is the webhook id the harness forwards (or an explicit event_id).
    """
    p = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if isinstance(p.get("approval"), dict):
        p = p["approval"]
    event_id = _first(payload, "webhook_id", "event_id")
    approval_id = _first(p, "approval_id", "id")
    dec = str(_first(p, "decision", "status", "outcome", default="")).lower()
    if dec in ("approved", "approve", "yes", "granted", "accepted"):
        decision = "approved"
    elif dec in ("rejected", "reject", "denied", "declined", "no"):
        decision = "rejected"
    else:
        approved = _first(p, "approved")
        decision = "approved" if approved is True else "rejected" if approved is False else None
    return (str(event_id) if event_id else None, str(approval_id) if approval_id else None, decision)
