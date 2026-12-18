"""One entry point for everything Sim Hours sends, shared by the HTTPS front door and the relay.

* ``call_tool`` – the four contract tools (describe, submit_order, order_status, deliver).
* ``webhook``   – a world → app webhook (approval.decided, refund.settled, …). It becomes a delivery
  to the product's live version with ``request_id = "wh:<webhook-id>"``, so a repeated webhook-id
  is answered from the first result and never acted on twice. A duplicate event under a *new*
  webhook-id (e.g. the same approval twice) is deduped by the app on its event ids.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.frontdoor.deliver import DeliverService
from harness.jsonutil import iso, utcnow
from harness.orders.service import OrderService
from harness.store import Store

log = logging.getLogger("vdh.dispatch")


class ToolError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code, self.message = code, message or code


TOOLS: list[dict[str, Any]] = [
    {"name": "describe", "description": "Who this harness is.", "inputSchema": {"type": "object", "properties": {}}},
    {
        "name": "submit_order",
        "description": "Accept a new_product or change order; poll order_status.",
        "inputSchema": {
            "type": "object",
            "required": ["order_id", "run_id", "kind", "client_name", "request_text", "world", "virtual_now"],
            "properties": {
                k: {}
                for k in (
                    "order_id",
                    "run_id",
                    "kind",
                    "client_name",
                    "request_text",
                    "world",
                    "virtual_now",
                    "product_id",
                    "model_gateway",
                )
            },
        },
    },
    {
        "name": "order_status",
        "description": "State of an order.",
        "inputSchema": {"type": "object", "required": ["order_id"], "properties": {"order_id": {"type": "string"}}},
    },
    {
        "name": "deliver",
        "description": "Pass one live request to the product's live version.",
        "inputSchema": {
            "type": "object",
            "required": ["product_id", "request_id", "kind", "virtual_now", "payload"],
            "properties": {k: {} for k in ("product_id", "request_id", "kind", "virtual_now", "payload")},
        },
    },
]


class Dispatcher:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        orders: OrderService,
        deliver: DeliverService,
        describe: dict[str, Any],
        workdir: Path,
    ):
        self.settings, self.store, self.orders, self.deliver_svc = settings, store, orders, deliver
        self._describe, self.workdir = describe, Path(workdir)

    # ------------------------------------------------------------------ contract tools ---------
    async def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        # optional output fields are omitted rather than null, so strict output schemas accept them
        return {k: v for k, v in (await self._call(name, arguments)).items() if v is not None}

    async def _call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = dict(arguments or {})
        if name == "describe":
            return self._describe
        if name == "submit_order":
            async with asyncio.timeout(9):
                return await self.orders.submit(args, args)
        if name == "order_status":
            if not args.get("order_id"):
                raise ToolError("invalid_arguments", "order_id is required")
            async with asyncio.timeout(4.5):
                return await self.orders.status(str(args["order_id"]))
        if name == "deliver":
            return await self._deliver(args)
        raise ToolError("unknown_tool", f"no tool named {name!r}")

    async def _deliver(self, args: dict[str, Any]) -> dict[str, Any]:
        """Scenarios reuse request ids across runs (CK-1, …): idempotency is per product (one per run)."""
        rid, pid = args.get("request_id"), args.get("product_id")
        if not (isinstance(rid, str) and rid and isinstance(pid, str) and pid):
            return await self.deliver_svc.deliver(args)
        res = await self.deliver_svc.deliver({**args, "request_id": f"{pid}|{rid}"})
        return {**res, "request_id": rid}

    async def list_tools(self) -> list[dict[str, Any]]:
        return TOOLS

    async def health(self) -> dict[str, Any]:
        return self._describe

    @property
    def describe_payload(self) -> dict[str, Any]:
        return self._describe

    # ------------------------------------------------------------------ world webhooks ---------
    async def webhook(
        self, *, webhook_id: str, run_id: str | None, envelope: dict[str, Any], product_id: str | None = None
    ) -> dict[str, Any]:
        self._log({"at": iso(utcnow()), "webhook_id": webhook_id, "run_id": run_id, "envelope": envelope})
        if not isinstance(envelope, dict):
            return {"received": False, "error": "envelope is not an object"}
        etype = str(envelope.get("type") or envelope.get("event") or "webhook")
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        pid = product_id or await self._product_for(run_id)
        if pid is None:
            log.warning("webhook %s (%s): no product for run %s", webhook_id, etype, run_id)
            return {"received": True, "status": "rejected", "summary": "no product for this run"}
        ts = envelope.get("timestamp")
        try:
            vnow = datetime.fromisoformat(str(ts).replace("Z", "+00:00")) if ts else datetime.now(UTC)
        except ValueError:
            vnow = datetime.now(UTC)
        res = await self._deliver(
            {
                "product_id": pid,
                "request_id": f"wh:{webhook_id}",
                "kind": etype,
                "virtual_now": vnow.isoformat(),
                "payload": {**data, "webhook_id": webhook_id, "event_type": etype},
            }
        )
        return {"received": True, "status": res.get("status"), "summary": res.get("summary", "")}

    async def _product_for(self, run_id: str | None) -> str | None:
        def _q(db):
            if run_id:
                r = db.execute(
                    "SELECT product_id FROM products WHERE sim_run_id=? ORDER BY created_at DESC LIMIT 1", (run_id,)
                ).fetchone()
                if r:
                    return r["product_id"]
            r = db.execute(
                "SELECT r.product_id FROM routes r JOIN products p USING(product_id) ORDER BY p.created_at DESC LIMIT 1"
            ).fetchone()
            return r["product_id"] if r else None

        return await self.store.call(_q)

    def _log(self, rec: dict[str, Any]) -> None:
        p = self.workdir / "logs" / "webhooks.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
