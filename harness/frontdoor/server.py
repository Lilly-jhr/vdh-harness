"""The front door (Factory contract v1, PLAN.md D2).

Two transports, one ``Dispatcher``:
* **Relay** (``SIMHOURS_RELAY_KEY`` set): the harness connects out to Sim Hours and long-polls its
  inbox (``harness/frontdoor/relay.py``). No public URL; nothing is signed over the relay.
* **HTTPS** (``SIMHOURS_SIGNING_SECRET`` set): MCP Streamable HTTP (stateless, JSON responses) at
  ``/`` and ``/mcp`` behind Standard Webhooks auth, plus ``POST /hooks/<product_id>`` for world
  webhooks signed with that product's ``world.webhook_secret``.

``GET /healthz`` is always served, unauthenticated.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.config import Settings, decode_whsec
from harness.contract.models import CONTRACT_VERSION
from harness.deploy.router import Router
from harness.deploy.supervisor import Supervisor
from harness.frontdoor.auth import AuthError, ReplayStore, WebhookAuth, raw_body_var, verify
from harness.frontdoor.deliver import DeliverService
from harness.frontdoor.dispatch import Dispatcher
from harness.orders.service import DEFAULT_TEMPLATE, ChangeHold, OrderService
from harness.secrets import SecretBox
from harness.store import Store

log = logging.getLogger("vdh.frontdoor")
REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS_VERSION = "0.1.0"


def _version() -> str:
    try:
        return (
            subprocess.run(
                ["git", "describe", "--always", "--dirty", "--tags"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            ).stdout.strip()
            or "0.1.0"
        )
    except (OSError, subprocess.SubprocessError):
        return "0.1.0"


def _raw_arguments() -> dict[str, Any] | None:
    """Tool arguments exactly as Sim Hours sent them (MCPServer drops fields we do not model)."""
    raw = raw_body_var.get()
    if not raw:
        return None
    try:
        msg = json.loads(raw)
    except ValueError:
        return None
    if isinstance(msg, dict):
        args = (msg.get("params") or {}).get("arguments")
        return args if isinstance(args, dict) else None
    return None


def describe_payload(settings: Settings) -> dict[str, Any]:
    # Only the required fields: Sim Hours' check rejected the git-describe version and the optional
    # harnesses/models objects with output_schema.
    out: dict[str, Any] = {"contract_version": CONTRACT_VERSION, "name": "vdh", "version": HARNESS_VERSION}
    if settings.harness_repo_url.startswith("https://") and "<" not in settings.harness_repo_url:
        out["repo_url"] = settings.harness_repo_url
    return out


def _build_services() -> tuple[str, Any]:
    """``VDH_BUILD_MODE=kernel``: new products go mold → builder ∥ examiner → gate (harness.stages).
    Anything else keeps the interim template path. ``VDH_REHEARSAL=1`` names product repos rehearsal-*."""
    mode = os.environ.get("VDH_BUILD_MODE", "template").lower()
    if mode != "kernel":
        return "template", None
    import secrets
    from datetime import UTC, datetime

    from harness.stages.services import default_routing, make_examiner, make_gate, make_services

    run_id = os.environ.get("VDH_HARNESS_RUN_ID") or (
        "hr-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(3)
    )
    svc = make_services(
        harness_run_id=run_id,
        rehearsal=os.environ.get("VDH_REHEARSAL", "0") == "1",
        routing=default_routing(),
        examine=make_examiner(),
        gate=make_gate(),
    )
    log.info("build mode kernel, harness run %s", run_id)
    return "kernel", svc


class Harness:
    """Everything the front door needs, created once per process."""

    def __init__(self, settings: Settings):
        self.settings = settings
        wd = settings.workdir
        wd.mkdir(parents=True, exist_ok=True)
        self.store = Store(wd / "harness.db")
        self.box = SecretBox(wd)
        self.router = Router(self.store)
        self.supervisor = Supervisor(self.store, wd)
        self.hold = ChangeHold()
        self.deliver = DeliverService(self.store, self.router, wd, hold=self.hold)
        webhook_base = settings.public_url if settings.transport() == "https" else None
        build_mode, services = _build_services()
        self.orders = OrderService(
            self.store,
            self.box,
            self.router,
            self.supervisor,
            wd,
            repo_url=settings.harness_repo_url,
            hold=self.hold,
            llm_env=_llm_env(settings),
            template=os.environ.get("VDH_TEMPLATE", DEFAULT_TEMPLATE),
            webhook_base=webhook_base,
            services=services,
            build_mode=build_mode,
        )
        self.dispatcher = Dispatcher(settings, self.store, self.orders, self.deliver, describe_payload(settings), wd)
        self.relay = None
        self._bg: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        await self.router.load()
        await self.orders.resume()
        self._bg = [
            asyncio.create_task(self.deliver.redrive_loop()),
            asyncio.create_task(self.supervisor.watch(self.orders.on_restart)),
        ]
        if self.settings.simhours_relay_key:
            from harness.frontdoor.relay import RelayClient

            self.relay = RelayClient(
                self.settings.simhours_relay_url,
                self.settings.simhours_relay_key.get_secret_value(),
                self.dispatcher,
                log_dir=self.settings.workdir / "logs",
                wait_s=self.settings.simhours_relay_wait_s,
                concurrency=self.settings.simhours_relay_workers,
                idle_gap_s=self.settings.simhours_relay_idle_gap_s,
            )
            self._bg.append(asyncio.create_task(self.relay.run()))
            log.info("relay transport: polling %s", self.settings.simhours_relay_url)

    async def stop(self) -> None:
        if self.relay is not None:
            await self.relay.stop()
        for t in self._bg:
            t.cancel()
        for t in self._bg:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await self.supervisor.close()
        await self.deliver.http.aclose()
        self.store.close()


def _llm_env(settings: Settings) -> dict[str, str]:
    """OpenAI-compatible model the apps use to read customer text, when an order offers no gateway.

    Order of preference: explicit VDH_LLM_* env, then Qwen via DashScope (DASHSCOPE_*; the user's choice
    for the finals, 2026-12-17), then the free tier. An order's own model_gateway overrides all of these
    per product (harness.orders.service.gateway_llm_env)."""
    base, key, model = (
        os.environ.get("VDH_LLM_BASE_URL"),
        os.environ.get("VDH_LLM_API_KEY"),
        os.environ.get("VDH_LLM_MODEL"),
    )
    if base and key and model:
        return {"VDH_LLM_BASE_URL": base, "VDH_LLM_API_KEY": key, "VDH_LLM_MODEL": model, "VDH_LLM_SOURCE": "env"}
    if os.environ.get("VDH_READER_PROVIDER") == "openrouter" and settings.openrouter_api_key:
        # routing change 2026-12-19: OpenRouter reports the cost of every call, so cost per delivery is measured
        return {
            "VDH_LLM_BASE_URL": "https://openrouter.ai/api/v1",
            "VDH_LLM_API_KEY": settings.openrouter_api_key.get_secret_value(),
            "VDH_LLM_MODEL": os.environ.get("VDH_READER_MODEL", "openai/gpt-4o-mini"),
            "VDH_LLM_SOURCE": "openrouter",
        }
    if settings.dashscope_base_url and settings.dashscope_api_key and settings.dashscope_model:
        return {
            "VDH_LLM_BASE_URL": settings.dashscope_base_url,
            "VDH_LLM_API_KEY": settings.dashscope_api_key.get_secret_value(),
            "VDH_LLM_MODEL": settings.dashscope_model,
            "VDH_LLM_SOURCE": "dashscope",
        }
    base = settings.free_tier_base_url
    key = settings.free_tier_api_key.get_secret_value() if settings.free_tier_api_key else None
    model = os.environ.get("FREE_TIER_MODEL")
    if base and key and model:
        return {"VDH_LLM_BASE_URL": base, "VDH_LLM_API_KEY": key, "VDH_LLM_MODEL": model, "VDH_LLM_SOURCE": "free"}
    return {}


def build_mcp(h: Harness) -> MCPServer:
    d = h.dispatcher
    mcp = MCPServer(
        "vdh", version=_version(), instructions="Verified Delivery Harness front door (Sim Hours Factory contract v1)."
    )

    @mcp.tool(description="Who this harness is: contract version, harnesses and models it routes to.")
    async def describe() -> dict[str, Any]:
        return await d.call_tool("describe", {})

    @mcp.tool(description="Accept a new_product or change order. Returns at once; poll order_status.")
    async def submit_order(
        order_id: str,
        run_id: str,
        kind: str,
        client_name: str,
        request_text: str,
        world: dict[str, Any],
        virtual_now: str,
        product_id: str | None = None,
        model_gateway: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args = {
            "order_id": order_id,
            "run_id": run_id,
            "kind": kind,
            "client_name": client_name,
            "request_text": request_text,
            "world": world,
            "virtual_now": virtual_now,
            "product_id": product_id,
            "model_gateway": model_gateway,
        }
        return await d.call_tool("submit_order", {**(_raw_arguments() or {}), **args})

    @mcp.tool(description="State of an order: queued|discovering|building|testing|deploying|live|failed.")
    async def order_status(order_id: str) -> dict[str, Any]:
        return await d.call_tool("order_status", {"order_id": order_id})

    @mcp.tool(description="Pass one live request to the product's live version. Same request_id → same result.")
    async def deliver(
        product_id: str,
        request_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args = {
            "product_id": product_id,
            "request_id": request_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "payload": payload or {},
        }
        return await d.call_tool("deliver", {**(_raw_arguments() or {}), **args})

    return mcp


def build_app(settings: Settings):
    h = Harness(settings)
    mcp = build_mcp(h)
    # Stateless + JSON: one POST = one JSON-RPC exchange; restarts never break a session.
    # host="0.0.0.0" turns off the SDK's DNS-rebinding guard: a tunnel's Host header varies and the
    # Standard Webhooks signature is the authentication.
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",  # noqa: S104
    )

    async def to_mcp(scope, receive, send):
        if scope["path"].rstrip("/") in ("", "/mcp"):
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await mcp_app(scope, receive, send)

    authed = None
    if settings.transport() == "https" or settings.simhours_signing_secret or settings.simhours_webhook_secret:
        with contextlib.suppress(ValueError):
            authed = WebhookAuth(
                to_mcp,
                key=settings.webhook_key(),
                replay=ReplayStore(h.store),
                log_path=settings.workdir / "logs" / "auth.jsonl",
                tolerance_s=settings.sig_tolerance_s,
            )

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "transport": settings.transport()})

    async def hooks(request: Request) -> JSONResponse:
        """World → app webhook over HTTPS, signed with the product's world.webhook_secret."""
        pid = request.path_params["product_id"]
        secret = await h.orders.webhook_secret_for(pid)
        if not secret:
            return JSONResponse({"error": "unknown product"}, status_code=410)
        body = await request.body()
        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            wid, _ = verify(decode_whsec(secret), headers, body, now=time.time(), tolerance_s=settings.sig_tolerance_s)
            env = json.loads(body)
        except (AuthError, ValueError) as e:
            return JSONResponse({"error": getattr(e, "reason", "bad body")}, status_code=401)
        res = await h.dispatcher.webhook(webhook_id=wid, run_id=None, envelope=env, product_id=pid)
        return JSONResponse(res)

    async def operator_release(request: Request) -> JSONResponse:
        """Operator hand fix: ship the product workspace as the next patch version. Localhost only."""
        if (request.client.host if request.client else "") not in ("127.0.0.1", "::1"):
            return JSONResponse({"error": "localhost only"}, status_code=403)
        body = await request.json()
        try:
            res = await h.orders.operator_release(
                body["product_id"], body.get("note") or "operator fix", body.get("report_order_id")
            )
        except Exception as e:  # report the failure to the operator; nothing was switched
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
        return JSONResponse(res)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with mcp_app.router.lifespan_context(mcp_app):  # runs the MCP session manager
            await h.start()
            try:
                yield
            finally:
                await h.stop()

    plain = Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/hooks/{product_id}", hooks, methods=["POST"]),
            Route("/operator/release", operator_release, methods=["POST"]),
        ],
        lifespan=lifespan,
    )

    async def app(scope, receive, send):
        if scope["type"] == "http" and not (
            scope["path"] in ("/healthz", "/operator/release") or scope["path"].startswith("/hooks/")
        ):
            if authed is None:
                await JSONResponse({"error": "https transport not configured"}, status_code=404)(scope, receive, send)
                return
            await authed(scope, receive, send)
        else:
            await plain(scope, receive, send)

    app.harness = h  # type: ignore[attr-defined]  # tests reach in
    return app
