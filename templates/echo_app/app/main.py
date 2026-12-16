"""Echo product app: a stand-in for a real product version (Phase 1 front-door plumbing).

Speaks the same HTTP contract as the product kernel (POST /deliver, GET /healthz, GET /readyz,
POST /admin/drain). Answers every delivery ``handled`` and dedupes by request_id in memory.
Test knobs (env): VDH_ECHO_DELAY_S (sleep before answering), VDH_ECHO_STATUS (force a status).
"""

from __future__ import annotations

import argparse
import asyncio
import os

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

VERSION = os.environ.get("VDH_VERSION", "0.0.0")
SEEN: dict[str, dict] = {}
DRAINING = False


async def deliver(req: Request) -> JSONResponse:
    d = await req.json()
    rid = d.get("request_id", "")
    if rid in SEEN:
        return JSONResponse(SEEN[rid])
    delay = float(os.environ.get("VDH_ECHO_DELAY_S", "0") or 0)
    if delay:
        await asyncio.sleep(delay)
    res = {
        "request_id": rid,
        "status": os.environ.get("VDH_ECHO_STATUS", "handled"),
        "summary": f"echo {VERSION}: {d.get('kind')}",
        "version": VERSION,
    }
    SEEN[rid] = res
    return JSONResponse(res)


async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "version": VERSION})


async def drain(_: Request) -> JSONResponse:
    global DRAINING
    DRAINING = True
    return JSONResponse({"draining": True})


app = Starlette(
    routes=[
        Route("/deliver", deliver, methods=["POST"]),
        Route("/healthz", healthz),
        Route("/readyz", healthz),
        Route("/admin/drain", drain, methods=["POST"]),
    ]
)

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    a = ap.parse_args()
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
