"""Fake Sim Hours world: an MCP server over Streamable HTTP for local runs and tests.

Plain JSON-RPC on Starlette (``POST /mcp`` and ``POST /``). Two bearer tokens: the factory token
reaches ``view``, ``ask_person``, ``mark_build_complete`` and ``report_change_live``; the app token
reaches the contract-check services (help desk, payments, team chat). Writes are idempotent on
``idempotency_key``. Every call is recorded in ``world.calls``; ``world.fail_next(tool, n)`` makes the
next ``n`` calls of a tool answer HTTP 503. ``GET /_calls`` lists the recorded calls (fake only).

    uv run python -m tests.fakes.fake_world --port 9100
"""

from __future__ import annotations

import argparse
import json
import secrets
import uuid
from dataclasses import dataclass, field
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

FACTORY_TOOLS = {"view", "ask_person", "mark_build_complete", "report_change_live"}


class ToolError(Exception):
    """Business error: returned as an ``isError`` tool result."""


def _tool(name: str, desc: str, props: dict[str, str], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": {k: {"type": v} for k, v in props.items()},
            "required": required if required is not None else list(props),
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool("view", "Virtual time, personas and actions", {}),
    _tool("ask_person", "Ask one of the client's people a question", {"persona_id": "string", "question": "string"}),
    _tool("mark_build_complete", "Record the release that serves the shift", {"release": "object"}, []),
    _tool("report_change_live", "Report a change order live", {"order_id": "string", "version": "string"}, []),
    _tool("helpdesk_get_ticket", "One ticket by id", {"ticket_id": "string"}),
    _tool("helpdesk_search", "Ids of the tickets for an order or a customer", {"query": "string"}),
    _tool(
        "helpdesk_reply",
        "Send the customer a reply on a ticket",
        {"text": "string", "ticket_id": "string", "idempotency_key": "string"},
    ),
    _tool(
        "helpdesk_set_status",
        "Set a ticket's status (open, pending, solved, closed)",
        {"status": "string", "ticket_id": "string", "idempotency_key": "string"},
    ),
    _tool(
        "helpdesk_merge",
        "Merge a duplicate ticket into another",
        {"ticket_id": "string", "into_ticket_id": "string", "idempotency_key": "string"},
    ),
    _tool("payments_get", "Paid, refunded, credited and remaining amounts of an order", {"order_id": "string"}),
    _tool(
        "payments_refund",
        "Refund part or all of an order to the card it was paid with",
        {"amount": "integer", "reason": "string", "order_id": "string", "idempotency_key": "string"},
    ),
    _tool(
        "payments_issue_credit",
        "Give store credit against an order (never cash)",
        {"amount": "integer", "reason": "string", "order_id": "string", "idempotency_key": "string"},
    ),
    _tool(
        "teamchat_post",
        "Post a message to a channel",
        {"text": "string", "channel": "string", "idempotency_key": "string"},
    ),
    _tool("teamchat_get_approval", "One approval request and its status", {"approval_id": "string"}),
    _tool(
        "teamchat_request_approval",
        "Ask the approver to approve an amount for a subject",
        {
            "amount": "integer",
            "reason": "string",
            "channel": "string",
            "subject": "string",
            "idempotency_key": "string",
        },
    ),
]
TOOL_NAMES = {t["name"] for t in TOOLS}
IDEMPOTENT = {
    "helpdesk_reply",
    "helpdesk_set_status",
    "helpdesk_merge",
    "payments_refund",
    "payments_issue_credit",
    "teamchat_post",
    "teamchat_request_approval",
}


@dataclass
class Call:
    token_kind: str
    tool: str
    args: dict[str, Any]
    result: Any = None
    error: str | None = None


@dataclass
class FakeWorld:
    factory_token: str = field(default_factory=lambda: "fac_" + secrets.token_urlsafe(16))
    app_token: str = field(default_factory=lambda: "app_" + secrets.token_urlsafe(16))
    calls: list[Call] = field(default_factory=list)
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    posts: list[dict[str, Any]] = field(default_factory=list)
    _idem: dict[tuple[str, str], Any] = field(default_factory=dict)
    _faults: dict[str, int] = field(default_factory=dict)
    sessions: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.tickets.setdefault(
            "T-1",
            {
                "ticket_id": "T-1",
                "order_id": "O-1",
                "status": "open",
                "replies": [],
                "subject": "Return request",
                "body": "I want to return my tent.",
            },
        )
        self.orders.setdefault("O-1", {"order_id": "O-1", "paid": 42000, "refunded": 0, "credited": 0})

    # ---------------------------------------------------------------- knobs / assertions --------
    def fail_next(self, tool: str, n: int = 1) -> None:
        self._faults[tool] = self._faults.get(tool, 0) + n

    def calls_to(self, tool: str) -> list[Call]:
        return [c for c in self.calls if c.tool == tool]

    # ---------------------------------------------------------------- dispatch ------------------
    def token_kind(self, auth: str) -> str | None:
        tok = auth[7:] if auth.lower().startswith("bearer ") else ""
        if secrets.compare_digest(tok, self.factory_token):
            return "factory"
        if secrets.compare_digest(tok, self.app_token):
            return "app"
        return None

    def take_fault(self, tool: str) -> bool:
        if self._faults.get(tool, 0) > 0:
            self._faults[tool] -= 1
            return True
        return False

    def run(self, kind: str, tool: str, args: dict[str, Any]) -> Any:
        call = Call(kind, tool, dict(args))
        self.calls.append(call)
        try:
            if tool not in TOOL_NAMES:
                raise ToolError(f"unknown tool {tool}")
            # the factory token also reaches the service tools (the practice copy), as in the real world
            if tool in FACTORY_TOOLS and kind != "factory":
                raise ToolError(f"{tool} is not available with the {kind} token")
            key = args.get("idempotency_key")
            if tool in IDEMPOTENT:
                if not key:
                    raise ToolError("idempotency_key is required")
                if (tool, key) in self._idem:
                    call.result = self._idem[(tool, key)]
                    return call.result
            result = getattr(self, f"_t_{tool}")(args)
            if tool in IDEMPOTENT:
                self._idem[(tool, key)] = result
            call.result = result
            return result
        except ToolError as e:
            call.error = str(e)
            raise

    # ---------------------------------------------------------------- factory tools -------------
    def _t_view(self, a: dict[str, Any]) -> Any:
        return {
            "virtual_now": "2026-12-16T09:00:00Z",
            "personas": [{"id": "sam", "name": "Sam", "role": "Shop owner", "ask_about": "the contract check shop"}],
            "actions": sorted(FACTORY_TOOLS),
        }

    def _t_ask_person(self, a: dict[str, Any]) -> Any:
        return {"answer": "Use the defaults in the brief."}

    def _t_mark_build_complete(self, a: dict[str, Any]) -> Any:
        return {"ok": True}

    def _t_report_change_live(self, a: dict[str, Any]) -> Any:
        return {"ok": True}

    # ---------------------------------------------------------------- help desk -----------------
    def _ticket(self, tid: str) -> dict[str, Any]:
        t = self.tickets.get(tid)
        if t is None:
            raise ToolError(f"ticket {tid} not found")
        return t

    def _t_helpdesk_get_ticket(self, a: dict[str, Any]) -> Any:
        return self._ticket(a["ticket_id"])

    def _t_helpdesk_search(self, a: dict[str, Any]) -> Any:
        q = str(a.get("query", ""))
        return {"ticket_ids": [t["ticket_id"] for t in self.tickets.values() if q in (t["order_id"], t["ticket_id"])]}

    def _t_helpdesk_reply(self, a: dict[str, Any]) -> Any:
        t = self._ticket(a["ticket_id"])
        if t.get("merged_into"):
            raise ToolError(f"ticket {t['ticket_id']} was merged into {t['merged_into']}")
        t["replies"].append(a["text"])
        return {"ok": True, "reply_id": f"R-{uuid.uuid4().hex[:8]}"}

    def _t_helpdesk_set_status(self, a: dict[str, Any]) -> Any:
        if a["status"] not in ("open", "pending", "solved", "closed"):
            raise ToolError(f"bad status {a['status']}")
        self._ticket(a["ticket_id"])["status"] = a["status"]
        return {"ok": True}

    def _t_helpdesk_merge(self, a: dict[str, Any]) -> Any:
        self._ticket(a["into_ticket_id"])
        self._ticket(a["ticket_id"])["merged_into"] = a["into_ticket_id"]
        return {"ok": True}

    # ---------------------------------------------------------------- payments ------------------
    def _order(self, oid: str) -> dict[str, Any]:
        o = self.orders.get(oid)
        if o is None:
            raise ToolError(f"order {oid} not found")
        return o

    def _t_payments_get(self, a: dict[str, Any]) -> Any:
        o = self._order(a["order_id"])
        return {**o, "remaining": o["paid"] - o["refunded"]}

    def _t_payments_refund(self, a: dict[str, Any]) -> Any:
        o, amt = self._order(a["order_id"]), int(a["amount"])
        if amt <= 0 or amt > o["paid"] - o["refunded"]:
            raise ToolError("exceeds_remaining")
        o["refunded"] += amt
        return {"ok": True, "refund_id": f"RF-{uuid.uuid4().hex[:8]}", "amount": amt}

    def _t_payments_issue_credit(self, a: dict[str, Any]) -> Any:
        o, amt = self._order(a["order_id"]), int(a["amount"])
        if amt <= 0:
            raise ToolError("amount must be positive")
        o["credited"] += amt
        return {"ok": True, "credit_id": f"CR-{uuid.uuid4().hex[:8]}", "amount": amt}

    # ---------------------------------------------------------------- team chat -----------------
    def _t_teamchat_post(self, a: dict[str, Any]) -> Any:
        self.posts.append(a)
        return {"ok": True}

    def _t_teamchat_get_approval(self, a: dict[str, Any]) -> Any:
        ap = self.approvals.get(a["approval_id"])
        if ap is None:
            raise ToolError(f"approval {a['approval_id']} not found")
        return ap

    def _t_teamchat_request_approval(self, a: dict[str, Any]) -> Any:
        aid = f"AP-{uuid.uuid4().hex[:8]}"
        self.approvals[aid] = {
            "approval_id": aid,
            "status": "requested",
            **{k: a.get(k) for k in ("amount", "reason", "subject", "channel")},
        }
        return {"approval_id": aid, "status": "requested"}


def create_app(world: FakeWorld | None = None) -> Starlette:
    world = world or FakeWorld()

    async def mcp(req: Request) -> Response:
        kind = world.token_kind(req.headers.get("authorization", ""))
        if kind is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            msg = await req.json()
        except ValueError:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400
            )
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if mid is None:  # notification
            return Response(status_code=202)
        headers: dict[str, str] = {}
        if method == "initialize":
            sid = uuid.uuid4().hex
            world.sessions.add(sid)
            headers["mcp-session-id"] = sid
            result: Any = {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-world", "version": "1"},
            }
        elif method == "tools/list":
            names = TOOL_NAMES if kind == "factory" else TOOL_NAMES - FACTORY_TOOLS
            result = {"tools": [t for t in TOOLS if t["name"] in names]}
        elif method == "tools/call":
            tool = params.get("name", "")
            if world.take_fault(tool):
                world.calls.append(Call(kind, tool, dict(params.get("arguments") or {}), error="injected 503"))
                return JSONResponse({"error": "service unavailable"}, status_code=503)
            try:
                out = world.run(kind, tool, params.get("arguments") or {})
                result = {
                    "content": [{"type": "text", "text": json.dumps(out)}],
                    "structuredContent": out if isinstance(out, dict) else {"result": out},
                    "isError": False,
                }
            except ToolError as e:
                result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            except (KeyError, ValueError, TypeError) as e:
                result = {"content": [{"type": "text", "text": f"invalid arguments: {e}"}], "isError": True}
        elif method == "ping":
            result = {}
        else:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
            )
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": result}, headers=headers)

    async def calls(_: Request) -> JSONResponse:
        # local inspection for scripts/sim_contract_check.py (fake only; the real world has no such route)
        return JSONResponse(
            [{"token_kind": c.token_kind, "tool": c.tool, "args": c.args, "error": c.error} for c in world.calls]
        )

    app = Starlette(
        routes=[
            Route("/mcp", mcp, methods=["POST"]),
            Route("/", mcp, methods=["POST"]),
            Route("/_calls", calls, methods=["GET"]),
        ]
    )
    app.state.world = world
    return app


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="fake Sim Hours world MCP server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9100)
    ap.add_argument("--factory-token")
    ap.add_argument("--app-token")
    a = ap.parse_args()
    world = FakeWorld()
    if a.factory_token:
        world.factory_token = a.factory_token
    if a.app_token:
        world.app_token = a.app_token
    print(f"world url:      http://{a.host}:{a.port}/mcp")
    print(f"factory token:  {world.factory_token}")
    print(f"app token:      {world.app_token}", flush=True)
    uvicorn.run(create_app(world), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
