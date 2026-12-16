"""Practice probes read only, chain ids into get_* tools, and stay within the call cap."""

from __future__ import annotations

import asyncio
import json
import socket

import uvicorn

from harness.discovery.probes import MAX_CALLS, _candidates, _harvest, _is_read, run_probes
from tests.fakes.fake_world import FakeWorld
from tests.fakes.fake_world import create_app as world_app


def test_harvest_and_candidates():
    ids: dict[str, set[str]] = {}
    _harvest({"ticket_ids": ["T-1", "T-2"], "order": {"order_id": "O-1", "customer": "c-9", "email": "a@b.c"}}, ids)
    assert _candidates("ticket_id", ids) == ["T-1", "T-2"]
    assert _candidates("order_id", ids) == ["O-1"]
    assert "a@b.c" in _candidates("query", ids)
    assert _candidates("approval_id", ids) == []


def test_read_classification():
    assert _is_read({"name": "helpdesk_get_ticket", "inputSchema": {"properties": {"ticket_id": {}}}})
    assert _is_read({"name": "payments_find_orders", "inputSchema": {"properties": {"query": {}}}})
    assert not _is_read({"name": "helpdesk_set_status", "inputSchema": {"properties": {"idempotency_key": {}}}})
    assert not _is_read({"name": "payments_refund", "inputSchema": {"properties": {"amount": {}}}})
    assert not _is_read({"name": "ask_person", "inputSchema": {}})


async def test_probes_against_fake_world(tmp_path):
    world = FakeWorld()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(world_app(world), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        from harness.world.client import WorldClient

        async with WorldClient(url, world.factory_token) as wc:
            tools = await wc.list_tools()
        n = await run_probes({"mcp_url": url, "factory_token": world.factory_token}, tools, tmp_path / "p.jsonl")
    finally:
        server.should_exit = True
        await task
    assert 0 < n <= MAX_CALLS
    called = [json.loads(line)["tool"] for line in (tmp_path / "p.jsonl").read_text().splitlines()]
    assert "helpdesk_search" in called
    writes = {"helpdesk_reply", "helpdesk_set_status", "payments_refund", "payments_issue_credit", "teamchat_post",
              "teamchat_request_approval", "helpdesk_merge", "mark_build_complete", "report_change_live"}
    assert not writes & set(called)
    assert not [c for c in world.calls if c.tool in writes]
