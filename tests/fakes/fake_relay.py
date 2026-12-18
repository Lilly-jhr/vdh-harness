"""Fake Sim Hours relay (``/api/mcp/relay``) for tests: an in-memory inbox behind MCP JSON-RPC.

Tools: ``endpoint_inbox_next`` (long-poll), ``endpoint_inbox_ack``, ``endpoint_reply`` and
``run_webhook_send``. ``relay.push(item)`` queues an item (a repeat ``message_id`` is offered again);
an offered item that is not acked within ``reoffer_after_s`` is offered again with the same id.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

RELAY_TOOLS = ["endpoint_inbox_next", "endpoint_inbox_ack", "endpoint_reply", "run_webhook_send"]


@dataclass
class FakeRelay:
    key: str = "swrelay.v1.test-key"
    reoffer_after_s: float = 30.0
    queue: list[dict[str, Any]] = field(default_factory=list)
    offered: dict[str, tuple[dict[str, Any], float]] = field(default_factory=dict)
    acks: list[str] = field(default_factory=list)
    replies: list[dict[str, Any]] = field(default_factory=list)
    webhooks_sent: list[dict[str, Any]] = field(default_factory=list)
    polls: int = 0
    unauthorized: int = 0

    def push(self, item: dict[str, Any]) -> str:
        item = dict(item)
        item.setdefault("message_id", uuid.uuid4().hex)
        item.setdefault("sent_wall_ms", int(time.time() * 1000))
        self.queue.append(item)
        return item["message_id"]

    def replies_for(self, mid: str) -> list[dict[str, Any]]:
        return [r for r in self.replies if r["message_id"] == mid]

    def _take(self) -> dict[str, Any] | None:
        if self.queue:
            item = self.queue.pop(0)
            self.offered[item["message_id"]] = (item, time.monotonic())
            return item
        now = time.monotonic()
        for mid, (item, at) in list(self.offered.items()):
            if mid not in self.acks and now - at >= self.reoffer_after_s:
                self.offered[mid] = (item, now)
                return item
        return None

    async def next_item(self, wait_s: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, min(25.0, wait_s))
        while True:
            item = self._take()
            if item is not None or time.monotonic() >= deadline:
                return item
            await asyncio.sleep(0.01)

    async def run(self, tool: str, a: dict[str, Any]) -> Any:
        if tool == "endpoint_inbox_next":
            self.polls += 1
            return {"item": await self.next_item(float(a.get("wait_s", 20)))}
        if tool == "endpoint_inbox_ack":
            mid = a["message_id"]
            known = mid in self.offered
            if known and mid not in self.acks:
                self.acks.append(mid)
            return {"acked": known}
        if tool == "endpoint_reply":
            mid = a["message_id"]
            if mid not in self.offered:
                status = "unknown"
            elif self.replies_for(mid):
                status = "duplicate"
            else:
                status = "accepted"
            self.replies.append(
                {"message_id": mid, "output": a.get("output"), "error": a.get("error"), "status": status}
            )
            return {"status": status}
        if tool == "run_webhook_send":
            dup = any(w["webhook_id"] == a["webhook_id"] for w in self.webhooks_sent)
            self.webhooks_sent.append(dict(a))
            return {"received": True, "duplicate": dup}
        raise KeyError(f"unknown tool {tool}")


def create_app(relay: FakeRelay | None = None) -> Starlette:
    relay = relay or FakeRelay()

    async def mcp(req: Request) -> Response:
        if req.headers.get("authorization", "") != f"Bearer {relay.key}":
            relay.unauthorized += 1
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        msg = await req.json()
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if mid is None:
            return Response(status_code=202)
        if method == "initialize":
            result: Any = {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-relay", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in RELAY_TOOLS]}
        elif method == "tools/call":
            try:
                out = await relay.run(params.get("name", ""), params.get("arguments") or {})
                result = {
                    "content": [{"type": "text", "text": json.dumps(out)}],
                    "structuredContent": out,
                    "isError": False,
                }
            except (KeyError, ValueError, TypeError) as e:
                result = {"content": [{"type": "text", "text": f"invalid: {e}"}], "isError": True}
        else:
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "not found"}})
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": result})

    app = Starlette(routes=[Route("/api/mcp/relay", mcp, methods=["POST"])])
    app.state.relay = relay
    return app
