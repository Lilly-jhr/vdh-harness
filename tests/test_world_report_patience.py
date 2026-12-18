"""Factory reports (mark_build_complete, report_change_live) outlast a slow Sim Hours instead of failing the order.

The Friday check run built, gated and deployed its app, then failed the order because mark_build_complete
timed out six times in a row (Sim Hours answered HTTP 504 on its side)."""

from __future__ import annotations

import pytest

import harness.orders.service as svc_mod
from harness.orders.service import OrderService
from harness.world.client import WorldError


class Stub:
    def __init__(self):
        self.events = []

    def _event(self, order_id, ev):
        self.events.append(ev)


def fake_client(script):
    """A WorldClient stand-in that plays `script`: exceptions are raised, anything else is returned."""
    calls = []

    class FakeWC:
        def __init__(self, url, token, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def call(self, tool, args):
            calls.append(tool)
            step = script[min(len(calls), len(script)) - 1]
            if isinstance(step, Exception):
                raise step
            return step

    return FakeWC, calls


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_s):
        return None

    monkeypatch.setattr(svc_mod.asyncio, "sleep", instant)


WORLD = {"mcp_url": "https://sim.test/mcp", "factory_token": "t"}


async def test_report_retries_through_timeouts_then_succeeds(monkeypatch):
    slow = WorldError("mark_build_complete", "gave up after 2 attempts: HTTP 504", retryable=True)
    wc, calls = fake_client([slow, slow, {"ok": True}])
    monkeypatch.setattr(svc_mod, "WorldClient", wc)
    s = Stub()
    res = await OrderService._world_call(s, WORLD, "mark_build_complete", {"order_id": "o"}, log_to="o")
    assert res == {"ok": True}
    assert calls == ["mark_build_complete"] * 3


async def test_resent_report_refused_as_already_done_counts_as_done(monkeypatch):
    slow = WorldError("mark_build_complete", "timed out", retryable=True)
    wc, _ = fake_client([slow, {"ok": False, "error": {"message": "build already marked complete"}}])
    monkeypatch.setattr(svc_mod, "WorldClient", wc)
    res = await OrderService._world_call(Stub(), WORLD, "mark_build_complete", {"order_id": "o"}, log_to="o")
    assert res["already"] is True


async def test_a_real_refusal_is_not_retried(monkeypatch):
    wc, calls = fake_client([WorldError("mark_build_complete", "release.version must be semver")])
    monkeypatch.setattr(svc_mod, "WorldClient", wc)
    with pytest.raises(WorldError, match="semver"):
        await OrderService._world_call(Stub(), WORLD, "mark_build_complete", {"order_id": "o"}, log_to="o")
    assert calls == ["mark_build_complete"]


async def test_gives_up_after_the_budget(monkeypatch):
    monkeypatch.setenv("VDH_WORLD_REPORT_MAX_S", "0")
    wc, calls = fake_client([WorldError("mark_build_complete", "HTTP 504", retryable=True)])
    monkeypatch.setattr(svc_mod, "WorldClient", wc)
    with pytest.raises(WorldError, match="504"):
        await OrderService._world_call(Stub(), WORLD, "mark_build_complete", {"order_id": "o"}, log_to="o")
    assert calls == ["mark_build_complete"]
