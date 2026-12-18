"""Generic world double: fixtures, not_found, idempotency, caps, faults, templates; served over MCP/HTTP."""

from __future__ import annotations

import pytest

from harness.examiner.matching import match_args, mismatches
from harness.examiner.models import WorldSpec
from harness.examiner.world_double import DoubleServer, ToolRefusal, TransportFault, WorldDouble, catalogue_from
from harness.world.client import WorldClient, WorldError

S, INT = {"type": "string"}, {"type": "integer"}
TOOLS = {
    "tools": [
        {"name": "orders_get", "inputSchema": {"type": "object", "properties": {"order_id": S}}},
        {
            "name": "orders_refund",
            "inputSchema": {
                "type": "object",
                "properties": {"order_id": S, "amount": INT, "idempotency_key": S},
                "required": ["order_id", "amount"],
            },
        },
        {
            "name": "chat_approve",
            "inputSchema": {"type": "object", "properties": {"amount": INT, "idem_key": S}},
            "sample_response": {"approval_id": "x", "status": "requested"},
        },
    ]
}
CAT = catalogue_from(TOOLS)


def spec(**kw) -> WorldSpec:
    base = {
        "fixtures": {"orders_get": [{"match": {"order_id": "O-1"}, "returns": {"order_id": "O-1", "paid": 500}}]},
        "caps": {"O-1": {"tools": ["orders_refund"], "match": {"order_id": "O-1"}, "max": 500}},
    }
    base.update(kw)
    return WorldSpec.model_validate(base)


def test_catalogue_marks_mutating_by_idempotency_param():
    assert not CAT["orders_get"].mutating
    assert CAT["orders_refund"].mutating and CAT["orders_refund"].idempotency_param == "idempotency_key"
    assert CAT["chat_approve"].mutating and CAT["chat_approve"].idempotency_param == "idem_key"


def test_reads_match_fixtures_case_insensitively_else_not_found():
    w = WorldDouble(spec(), CAT)
    assert w.call("orders_get", {"order_id": "o-1"})["paid"] == 500
    with pytest.raises(ToolRefusal, match="not_found"):
        w.call("orders_get", {"order_id": "O-2"})
    with pytest.raises(ToolRefusal, match="unknown"):
        w.call("orders_get", {"order_id": "O-1", "extra": 1})
    with pytest.raises(ToolRefusal, match="unknown tool"):
        w.call("nope", {})


def test_mutations_dedupe_on_key_and_respect_caps():
    w = WorldDouble(spec(), CAT)
    a = w.call("orders_refund", {"order_id": "O-1", "amount": 300, "idempotency_key": "k1"})
    assert w.call("orders_refund", {"order_id": "O-1", "amount": 300, "idempotency_key": "k1"}) == a
    assert len(w.effects) == 1 and w.replays == {"orders_refund": 1}
    with pytest.raises(ToolRefusal, match="exceeds_remaining"):
        w.call("orders_refund", {"order_id": "O-1", "amount": 201, "idempotency_key": "k2"})
    w.call("orders_refund", {"order_id": "O-1", "amount": 200, "idempotency_key": "k3"})
    assert sum(e.args["amount"] for e in w.effects) == 500
    with pytest.raises(ToolRefusal, match="required"):
        w.call("orders_refund", {"order_id": "O-1", "amount": 1})
    with pytest.raises(ToolRefusal, match="integer"):
        w.call("orders_refund", {"order_id": "O-1", "amount": 1.5, "idempotency_key": "k4"})


def test_sample_response_ids_are_fresh_and_captured():
    w = WorldDouble(spec(), CAT)
    r1 = w.call("chat_approve", {"amount": 1, "idem_key": "a"})
    r2 = w.call("chat_approve", {"amount": 2, "idem_key": "b"})
    assert r1["approval_id"] != r2["approval_id"] and r1["status"] == "requested"
    assert w.captured["approval_id"] == r1["approval_id"]


def test_templates_and_refusal_fixtures_on_mutating_tools():
    s = spec(
        fixtures={
            "orders_refund": [
                {"match": {"order_id": "O-9"}, "status": 409, "returns": {"error": "frozen"}},
                {"match": {}, "returns": {"refund_id": "{{id}}", "amount": "{{args.amount}}"}},
            ]
        }
    )
    w = WorldDouble(s, CAT)
    r = w.call("orders_refund", {"order_id": "O-1", "amount": 7, "idempotency_key": "k"})
    assert r["amount"] == 7 and r["refund_id"].startswith("refund-")
    with pytest.raises(ToolRefusal, match="frozen"):
        w.call("orders_refund", {"order_id": "O-9", "amount": 7, "idempotency_key": "k9"})
    assert len(w.effects) == 1 and w.refused[0]["error"] == "frozen"


def test_faults_times_after_calls_and_lost_reply():
    s = spec(
        faults=[
            {"tool": "orders_get", "times": 2, "after_calls": 1},
            {"tool": "orders_refund", "times": 1, "lost_reply": True},
        ]
    )
    w = WorldDouble(s, CAT)
    w.call("orders_get", {"order_id": "O-1"})
    for _ in range(2):
        with pytest.raises(TransportFault):
            w.call("orders_get", {"order_id": "O-1"})
    w.call("orders_get", {"order_id": "O-1"})
    with pytest.raises(TransportFault):
        w.call("orders_refund", {"order_id": "O-1", "amount": 5, "idempotency_key": "z"})
    assert len(w.effects) == 1  # it took effect although the reply was lost
    w.call("orders_refund", {"order_id": "O-1", "amount": 5, "idempotency_key": "z"})
    assert len(w.effects) == 1 and w.replays["orders_refund"] == 1


def test_matching_operators():
    assert not mismatches({"status": {"$in": ["handled", "deferred"]}}, {"status": "deferred", "x": 1})
    assert mismatches({"amount": {"$lte": 5}}, {"amount": 6})
    assert not mismatches({"text": {"$contains": ["r1", "R5"]}}, {"text": "per R1 and R5"})
    assert mismatches({"a": 1}, {"a": True})  # bools are not numbers
    assert match_args({"email": "Pat@Example.com"}, {"email": "pat@example.com ", "x": 1})
    assert not match_args({"order_id": "O-1"}, {})


async def test_served_over_mcp_http_to_the_real_client():
    async with DoubleServer() as srv:
        w = srv.register(WorldDouble(spec(faults=[{"tool": "orders_get", "times": 1}]), CAT))
        other = srv.register(WorldDouble(spec(), CAT))
        async with WorldClient(srv.url, w.token, max_attempts=3) as wc:
            names = {t["name"] for t in await wc.list_tools()}
            assert names == {"orders_get", "orders_refund", "chat_approve"}
            assert (await wc.call("orders_get", {"order_id": "O-1"}))["paid"] == 500  # 503 retried
            await wc.call("orders_refund", {"order_id": "O-1", "amount": 10, "idempotency_key": "q"})
            with pytest.raises(WorldError, match="not_found"):
                await wc.call("orders_get", {"order_id": "O-404"})
        async with WorldClient(srv.url, "wrong-token", max_attempts=1) as bad:
            with pytest.raises(WorldError):
                await bad.list_tools()
        assert len(w.effects) == 1 and not other.effects  # the token isolates trials
