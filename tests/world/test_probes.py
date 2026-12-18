"""Practice probes read only, chain ids into get_* tools, and stay within the call cap."""

from __future__ import annotations

import asyncio
import json
import socket

import uvicorn

from harness.discovery.probes import MAX_CALLS, MAX_GUESS_CALLS, _candidates, _harvest, _is_read, run_probes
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
    assert 0 < n <= MAX_CALLS + MAX_GUESS_CALLS + 20  # + chained reads after a guess hits
    called = [json.loads(line)["tool"] for line in (tmp_path / "p.jsonl").read_text().splitlines()]
    assert "helpdesk_search" in called
    writes = {
        "helpdesk_reply",
        "helpdesk_set_status",
        "payments_refund",
        "payments_issue_credit",
        "teamchat_post",
        "teamchat_request_approval",
        "helpdesk_merge",
        "mark_build_complete",
        "report_change_live",
    }
    assert not writes & set(called)
    assert not [c for c in world.calls if c.tool in writes]


def test_guessing_helpers():
    from harness.discovery.probes import _guess_order, _nonempty, synthetic_ids, text_tokens

    toks = text_tokens("Order HO-101 from avery@example.com; see R5 and v2; ticket TK-101, TK-101 again")
    assert toks[0] == "TK-101" and "HO-101" in toks and "avery@example.com" in toks
    assert not any(t.lower().startswith(("r", "v")) and t[1:].lstrip("-").isdigit() for t in toks)
    assert _guess_order("ticket_id", toks)[0] == "TK-101"
    assert _guess_order("email", toks)[0] == "avery@example.com"
    g = synthetic_ids("ticket_id")
    assert "TK-101" in g and "T-101" in g and len(g) <= 30
    assert not _nonempty({"order_ids": [], "status": "ok"}) and _nonempty({"ticket": {"id": "TK-1"}})


async def test_guessing_finds_seeded_ids_and_chains(tmp_path, monkeypatch):
    """Searches find nothing; a guessed ticket id hits and its answer feeds the order read."""
    import harness.discovery.probes as probes
    from harness.world.client import WorldError

    calls: list[tuple[str, dict]] = []

    class Stub:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call(self, name, args):
            calls.append((name, args))
            if name == "helpdesk_get_ticket" and args["ticket_id"] == "TK-101":
                return {"ok": True, "data": {"response": {"ticket": {"id": "TK-101", "order_id": "HO-101"}}}}
            if name == "payments_get_order" and args["order_id"] == "HO-101":
                return {"ok": True, "data": {"response": {"order_id": "HO-101", "lines": [{"line_id": "L1"}]}}}
            if name == "payments_find_orders":
                return {"ok": True, "data": {"response": {"order_ids": []}}}
            raise WorldError(name, "not_found")

    monkeypatch.setattr(probes, "WorldClient", Stub)
    tools = [
        {
            "name": "helpdesk_get_ticket",
            "description": "One ticket",
            "inputSchema": {"properties": {"ticket_id": {"type": "string"}}, "required": ["ticket_id"]},
        },
        {
            "name": "payments_get_order",
            "description": "One order of a ticket",
            "inputSchema": {"properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
        },
        {
            "name": "payments_find_orders",
            "description": "orders of a customer",
            "inputSchema": {"properties": {"query": {"type": "string"}}, "required": ["query"]},
        },
    ]
    await probes.run_probes({"mcp_url": "x", "factory_token": "t"}, tools, tmp_path / "p.jsonl")
    assert ("helpdesk_get_ticket", {"ticket_id": "TK-101"}) in calls
    assert ("payments_get_order", {"order_id": "HO-101"}) in calls
    assert len(calls) <= probes.MAX_CALLS + probes.MAX_GUESS_CALLS + 20
