"""Product app HTTP surface (kernel; not edited by builders): POST /deliver, GET /healthz, GET /readyz,
POST /admin/drain.

Env (set by the harness supervisor): VDH_WORLD_MCP_URL, VDH_APP_TOKEN, VDH_STATE_DB, VDH_POLICY_PATH
(params.json; default app/domain/params.json), VDH_VERSION, VDH_PRODUCT_ID, VDH_LOG_DIR; optional
VDH_LLM_BASE_URL / VDH_LLM_API_KEY / VDH_LLM_MODEL (runtime reading), VDH_RESPONSE_BUDGET_S (default 75),
VDH_WORLD_TIMEOUT_S (default 30).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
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

from app.kernel.engine import Engine
from app.kernel.state import State
from app.kernel.world import World

log = logging.getLogger("kernel.main")
HERE = Path(__file__).resolve().parent.parent


def load_params() -> dict:
    path = Path(os.environ.get("VDH_POLICY_PATH") or HERE / "app" / "domain" / "params.json")
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def build_engine(client=None, *, domain=None) -> Engine:
    if client is None:
        from harness.world.client import WorldClient

        client = WorldClient(
            os.environ["VDH_WORLD_MCP_URL"],
            os.environ["VDH_APP_TOKEN"],
            timeout_s=float(os.environ.get("VDH_WORLD_TIMEOUT_S", "30")),
            max_attempts=2,
        )
    params = load_params()
    domain = domain or importlib.import_module("app.domain.handlers")
    state = State(os.environ.get("VDH_STATE_DB") or HERE / "state.db")
    world = World(client, extra_mutating=(params.get("_kernel") or {}).get("mutating_tools"))
    return Engine(
        world,
        state,
        params,
        domain,
        product_id=os.environ.get("VDH_PRODUCT_ID", ""),
        version=os.environ.get("VDH_VERSION", "0.0.0"),
        log_dir=os.environ.get("VDH_LOG_DIR") or None,
        response_budget_s=float(os.environ.get("VDH_RESPONSE_BUDGET_S", "75")),
    )


def create_app(engine: Engine) -> Starlette:
    @asynccontextmanager
    async def lifespan(_app: Starlette):
        task = asyncio.create_task(engine.job_loop())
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
        resp = await engine.handle(d)
        return JSONResponse({"request_id": d.get("request_id"), "version": engine.version, **resp})

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": engine.version, "draining": engine.draining})

    async def readyz(_: Request) -> JSONResponse:
        try:
            engine.s.delivery("__readyz__")
            ok = hasattr(engine.domain, "decide")
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
        sets = [r.get("id") for r in engine.params.get("rule_sets") or []]
        return JSONResponse({"ok": ok, "version": engine.version, "rule_sets": sets}, status_code=200 if ok else 503)

    async def drain(_: Request) -> JSONResponse:
        engine.draining = True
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
    uvicorn.run(create_app(build_engine()), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
