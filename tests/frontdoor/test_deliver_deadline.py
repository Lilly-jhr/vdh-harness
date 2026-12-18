"""deliver answers by the caller's deadline, not only by its own budget from arrival (incident 004)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

import httpx

from harness.frontdoor import timing
from harness.frontdoor.deliver import DeliverService
from harness.frontdoor.relay import RelayClient
from tests.fakes.fake_relay import FakeRelay, create_app

ARGS = {
    "product_id": "p1",
    "request_id": "r1",
    "kind": "ticket.created",
    "virtual_now": "2026-12-14T13:00:00+00:00",
    "payload": {"ticket_id": "TK-1"},
}


class _SlowAppDeliver(DeliverService):
    """DeliverService with storage stubbed out and an app that takes ``app_s`` to answer."""

    def __init__(self, app_s: float):
        self.default_deadline_s, self.hold, self.app_s = 60.0, None, app_s
        self._inflight, self._sem, self.redriven = {}, {}, []
        self.router = SimpleNamespace(snapshot=lambda pid: SimpleNamespace(version="1.0.0"))

    async def _get(self, request_id):
        return None

    async def _product(self, product_id):
        return {"deadline_s": 60}

    async def _insert(self, d, received_at, product):
        pass

    async def _finalise(self, d, resp, received_at, t0, product):
        pass

    async def _enqueue_redrive(self, request_id, product_id, reason):
        self.redriven.append(request_id)

    async def _call_app(self, route, d):
        await asyncio.sleep(self.app_s)
        return {"request_id": d.request_id, "status": "handled", "served_by_version": "1.0.0", "summary": "ok"}


async def test_caller_deadline_cuts_the_wait_and_defers():
    svc = _SlowAppDeliver(app_s=30)
    token = timing.ANSWER_BY.set(time.time() + 0.3)  # what a slow relay queue leaves us
    try:
        t = time.monotonic()
        resp = await svc.deliver(dict(ARGS))
        took = time.monotonic() - t
    finally:
        timing.ANSWER_BY.reset(token)
    assert resp["status"] == "deferred"
    assert took < 2, took  # not the 52 s budget from arrival
    assert svc.redriven == ["r1"]  # the work still finishes later


async def test_without_caller_deadline_the_app_answers():
    svc = _SlowAppDeliver(app_s=0.05)
    resp = await svc.deliver(dict(ARGS))
    assert resp["status"] == "handled" and svc.redriven == []


async def test_relay_sets_answer_by_from_the_item_deadline(tmp_path):
    seen: list[float | None] = []

    class Dispatcher:
        async def call_tool(self, name, arguments):
            seen.append(timing.ANSWER_BY.get())
            return {"ok": True}

        async def health(self):
            return {"contract_version": "1"}

        async def webhook(self, **kw):
            return {"ok": True}

    relay = FakeRelay()
    deadline = time.time() + 60
    mid = relay.push({"kind": "call", "tool": "deliver", "arguments": {}, "deadline_ms": int(deadline * 1000)})
    c = RelayClient(
        "http://relay.test/api/mcp/relay",
        relay.key,
        Dispatcher(),
        concurrency=1,
        log_dir=tmp_path,
        wait_s=0.1,
        backoff=(0.01, 0.05),
        transport=httpx.ASGITransport(app=create_app(relay)),
    )
    task = asyncio.create_task(c.run())
    try:
        for _ in range(200):
            if relay.replies_for(mid):
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await c.stop()
    assert seen and seen[0] is not None
    assert abs(seen[0] - (deadline - timing.REPLY_MARGIN_S)) < 1.0
    assert timing.ANSWER_BY.get() is None  # reset after the item
