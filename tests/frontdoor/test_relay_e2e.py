"""Whole path over the relay: fake relay + fake world + the real harness (dispatcher, orders, app process)."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from datetime import UTC, datetime

import uvicorn

from harness.config import Settings
from harness.frontdoor.server import Harness
from tests.fakes.fake_relay import FakeRelay
from tests.fakes.fake_relay import create_app as relay_app
from tests.fakes.fake_world import FakeWorld
from tests.fakes.fake_world import create_app as world_app


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.asynccontextmanager
async def _serve(app, port: int):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield
    finally:
        server.should_exit = True
        await task


async def _reply(relay: FakeRelay, mid: str, timeout: float = 60) -> dict:
    for _ in range(int(timeout / 0.05)):
        rs = relay.replies_for(mid)
        if rs:
            return rs[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"no reply for {mid}")


async def _call(relay: FakeRelay, tool: str, args: dict) -> dict:
    r = await _reply(relay, relay.push({"kind": "call", "tool": tool, "arguments": args}))
    assert r["error"] is None, r
    return r["output"]


async def test_relay_contract_path(tmp_path):
    relay, world = FakeRelay(), FakeWorld()
    rp, wp = _port(), _port()
    settings = Settings(
        _env_file=None,
        simhours_relay_key=relay.key,
        simhours_relay_url=f"http://127.0.0.1:{rp}/api/mcp/relay",
        simhours_workdir=tmp_path,
        harness_repo_url="https://github.com/example/vdh-harness",
    )
    async with _serve(relay_app(relay), rp), _serve(world_app(world), wp):
        h = Harness(settings)
        await h.start()
        try:
            wurl = f"http://127.0.0.1:{wp}/mcp"
            assert (await _call(relay, "describe", {}))["contract_version"] == "1"
            now = datetime.now(UTC).isoformat()
            order = {
                "order_id": "o1",
                "run_id": "run1",
                "kind": "new_product",
                "client_name": "Test shop",
                "request_text": "returns desk",
                "virtual_now": now,
                "world": {
                    "mcp_url": wurl,
                    "factory_token": world.factory_token,
                    "app_token": world.app_token,
                    "webhook_secret": "whsec_dGVzdA==",
                    "expires_at": now,
                },
            }
            sub = await _call(relay, "submit_order", order)
            assert sub["accepted"] is True
            pid = sub["product_id"]
            for _ in range(600):
                st = await _call(relay, "order_status", {"order_id": "o1"})
                if st["state"] in ("live", "failed"):
                    break
                await asyncio.sleep(0.1)
            assert st["state"] == "live", st
            assert st["release"] == "1.0.0"
            mbc = world.calls_to("mark_build_complete")
            assert mbc and mbc[0].args["order_id"] == "o1" and mbc[0].args["release"]["product_id"] == pid
            assert "webhook_url" not in mbc[0].args["release"]  # over relay

            d = {
                "product_id": pid,
                "request_id": "r1",
                "kind": "ticket.created",
                "virtual_now": now,
                "payload": {"ticket_id": "T-1", "order_id": ""},
            }
            first = await _call(relay, "deliver", d)
            again = await _call(relay, "deliver", d)
            assert first == again and first["status"] in ("handled", "deferred", "rejected")
            assert first["served_by_version"] == "1.0.0"

            env = {
                "type": "approval.decided",
                "timestamp": now,
                "data": {"approval_id": "A-unknown", "subject": "T-1", "amount": 100, "decision": "approved"},
            }
            mid = relay.push({"kind": "webhook", "run_id": "run1", "webhook_id": "wh_1", "body": env})
            wr = await _reply(relay, mid)
            assert wr["error"] is None and wr["output"]["received"] is True

            # a later run reuses the same order_id and request ids: it must get its own product and answers
            sub2 = await _call(relay, "submit_order", {**order, "run_id": "run2"})
            assert sub2["accepted"] is True and sub2["product_id"] != pid
            for _ in range(600):
                st2 = await _call(relay, "order_status", {"order_id": "o1"})
                if st2["state"] in ("live", "failed"):
                    break
                await asyncio.sleep(0.1)
            assert st2["state"] == "live", st2
            assert len(world.calls_to("mark_build_complete")) == 2
            d2 = await _call(relay, "deliver", {**d, "product_id": sub2["product_id"]})
            assert d2["request_id"] == "r1" and d2["served_by_version"] == "1.0.0"
            assert len(world.calls_to("helpdesk_get_ticket")) >= 2  # really handled again, not replayed
        finally:
            await h.stop()
