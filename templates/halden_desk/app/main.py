"""Halden Trail refund desk: product app HTTP surface (POST /deliver, /healthz, /readyz, /admin/drain).

Env (set by the harness supervisor): VDH_WORLD_MCP_URL, VDH_APP_TOKEN, VDH_STATE_DB, VDH_POLICY_PATH,
VDH_VERSION, VDH_PRODUCT_ID, VDH_LOG_DIR; optional VDH_LLM_BASE_URL / VDH_LLM_API_KEY / VDH_LLM_MODEL,
VDH_RESPONSE_BUDGET_S (default 75).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.desk import Desk
from app.state import State
from app.world_adapter import WorldAdapter

log = logging.getLogger("halden.main")
HERE = Path(__file__).resolve().parent.parent


def load_policy() -> dict:
    path = Path(os.environ.get("VDH_POLICY_PATH") or HERE / "policy.json")
    return json.loads(path.read_text(encoding="utf-8"))


def build_desk(client=None) -> Desk:
    if client is None:
        from harness.world.client import WorldClient

        # Incident 003 (run 01a27ed9): world calls took 32–39 s; a 20 s timeout meant no call could finish
        # and every retry added load. Wait long, retry little.
        client = WorldClient(
            os.environ["VDH_WORLD_MCP_URL"],
            os.environ["VDH_APP_TOKEN"],
            timeout_s=float(os.environ.get("VDH_WORLD_TIMEOUT_S", "90")),
            max_attempts=2,
        )
    policy = load_policy()
    units = policy.get("money_units", "minor")
    state = State(os.environ.get("VDH_STATE_DB") or HERE / "state.db")
    return Desk(
        WorldAdapter(client, money_units=units),
        state,
        policy,
        version=os.environ.get("VDH_VERSION", "0.0.0"),
        log_dir=os.environ.get("VDH_LOG_DIR") or None,
        response_budget_s=float(os.environ.get("VDH_RESPONSE_BUDGET_S", "75")),
    )


def create_app(desk: Desk) -> Starlette:
    @asynccontextmanager
    async def lifespan(_app: Starlette):
        task = asyncio.create_task(desk.job_loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def deliver(req: Request) -> JSONResponse:
        try:
            d = await req.json()
        except ValueError:
            return JSONResponse({"status": "rejected", "summary": "invalid delivery: body is not JSON"})
        if not isinstance(d, dict):
            return JSONResponse({"status": "rejected", "summary": "invalid delivery: body is not an object"})
        resp = await desk.handle(d)
        return JSONResponse({"request_id": d.get("request_id"), "version": desk.version, **resp})

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": desk.version, "draining": desk.draining})

    async def readyz(_: Request) -> JSONResponse:
        try:
            desk.s.delivery("__readyz__")
            ok = bool(desk.policy.get("rule_sets"))
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
        return JSONResponse(
            {"ok": ok, "version": desk.version, "rule_sets": [r["id"] for r in desk.policy["rule_sets"]]},
            status_code=200 if ok else 503,
        )

    async def drain(_: Request) -> JSONResponse:
        desk.draining = True
        return JSONResponse({"draining": True})

    return Starlette(
        routes=[
            Route("/deliver", deliver, methods=["POST"]),
            Route("/healthz", healthz),
            Route("/readyz", readyz),
            Route("/admin/drain", drain, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(build_desk()), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
