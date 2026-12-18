import asyncio
import json
import time

import httpx
import pytest

from harness.frontdoor.relay import RelayClient
from tests.fakes.fake_relay import FakeRelay, create_app

URL = "http://relay.test/api/mcp/relay"


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class StubDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.webhooks: list[dict] = []

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, arguments))
        if name == "boom":
            raise RuntimeError("kaboom")
        if name not in ("describe", "submit_order", "order_status", "deliver"):
            raise ToolError("unknown_tool", name)
        return {"tool": name, "echo": arguments}

    async def health(self) -> dict:
        return {"contract_version": "1", "name": "vdh", "version": "test"}

    async def webhook(self, *, webhook_id: str, run_id: str | None, envelope: dict) -> dict:
        self.webhooks.append({"webhook_id": webhook_id, "run_id": run_id, "envelope": envelope})
        return {"ok": True}


@pytest.fixture
def relay() -> FakeRelay:
    return FakeRelay()


@pytest.fixture
def dispatcher() -> StubDispatcher:
    return StubDispatcher()


async def _wait(cond, timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def _running(relay: FakeRelay, dispatcher: StubDispatcher, tmp_path, key: str | None = None):
    c = RelayClient(
        URL,
        key or relay.key,
        dispatcher,
        concurrency=2,
        log_dir=tmp_path,
        wait_s=0.1,
        backoff=(0.01, 0.05),
        transport=httpx.ASGITransport(app=create_app(relay)),
    )
    return c, asyncio.create_task(c.run())


async def _stop(c: RelayClient, task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await c.stop()


async def test_call_item_replies_with_output(relay, dispatcher, tmp_path):
    mid = relay.push({"kind": "call", "tool": "order_status", "arguments": {"order_id": "o1"}})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await _stop(c, t)
    r = relay.replies_for(mid)[0]
    assert r["status"] == "accepted"
    assert r["output"] == {"tool": "order_status", "echo": {"order_id": "o1"}}
    assert mid in relay.acks
    assert dispatcher.calls == [("order_status", {"order_id": "o1"})]


async def test_nested_jsonrpc_call_shape(relay, dispatcher, tmp_path):
    mid = relay.push({"type": "call", "params": {"name": "deliver", "arguments": {"request_id": "r1"}}})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await _stop(c, t)
    assert dispatcher.calls == [("deliver", {"request_id": "r1"})]


async def test_health_and_probe(relay, dispatcher, tmp_path):
    h = relay.push({"kind": "health"})
    p = relay.push({"kind": "probe"})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(h) and relay.replies_for(p))
    await _stop(c, t)
    assert relay.replies_for(h)[0]["output"]["contract_version"] == "1"
    assert relay.replies_for(p)[0]["output"] == {"ok": True}


async def test_webhook_goes_to_dispatcher(relay, dispatcher, tmp_path):
    env = {
        "type": "approval.decided",
        "timestamp": "2026-12-14T13:00:00Z",
        "data": {"approval_id": "A1", "decision": "approved"},
    }
    mid = relay.push({"kind": "webhook", "run_id": "run_1", "webhook_id": "wh_1", "body": json.dumps(env)})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await _stop(c, t)
    assert dispatcher.webhooks == [{"webhook_id": "wh_1", "run_id": "run_1", "envelope": env}]


async def test_same_message_id_handled_once(relay, dispatcher, tmp_path):
    item = {"message_id": "m-dup", "kind": "call", "tool": "submit_order", "arguments": {"order_id": "o1"}}
    relay.push(item)
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for("m-dup"))
    relay.push(item)  # re-offered with the same message_id
    await _wait(lambda: len(relay.replies_for("m-dup")) == 2)
    await _stop(c, t)
    assert len(dispatcher.calls) == 1
    first, second = relay.replies_for("m-dup")
    assert first["output"] == second["output"]
    assert second["status"] == "duplicate"


async def test_unacked_reoffer_is_not_handled_twice(relay, dispatcher, tmp_path):
    relay.reoffer_after_s = 0.0
    mid = relay.push({"kind": "call", "tool": "describe", "arguments": {}})
    relay.offered[mid] = (relay.queue.pop(0), 0.0)  # offered once already, never acked
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await asyncio.sleep(0.2)
    await _stop(c, t)
    assert len(dispatcher.calls) == 1


async def test_dispatcher_errors_become_error_replies(relay, dispatcher, tmp_path):
    boom = relay.push({"kind": "call", "tool": "boom", "arguments": {}})
    unknown = relay.push({"kind": "call", "tool": "nope", "arguments": {}})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(boom) and relay.replies_for(unknown))
    await _stop(c, t)
    assert relay.replies_for(boom)[0]["error"]["code"] == "internal_error"
    assert relay.replies_for(boom)[0]["output"] is None
    assert relay.replies_for(unknown)[0]["error"]["code"] == "unknown_tool"


async def test_expired_deadline_replies_deadline(relay, dispatcher, tmp_path):
    mid = relay.push(
        {
            "kind": "call",
            "tool": "deliver",
            "arguments": {},
            "sent_wall_ms": int(time.time() * 1000) - 70_000,
            "deadline_ms": 60_000,
        }
    )
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await _stop(c, t)
    assert relay.replies_for(mid)[0]["error"]["code"] == "deadline"
    assert dispatcher.calls == []


async def test_bad_key_backs_off_and_keeps_running(relay, dispatcher, tmp_path):
    c, t = await _running(relay, dispatcher, tmp_path, key="swrelay.v1.wrong")
    await _wait(lambda: relay.unauthorized >= 4)
    assert not t.done()
    assert c.errors >= 2
    await _stop(c, t)


async def test_items_logged_with_secrets_redacted(relay, dispatcher, tmp_path):
    mid = relay.push(
        {
            "kind": "call",
            "tool": "submit_order",
            "arguments": {
                "order_id": "o1",
                "world": {"factory_token": "eyJsecret", "app_token": "eyJapp", "webhook_secret": "whsec_x"},
            },
        }
    )
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await _stop(c, t)
    text = (tmp_path / "relay_items.jsonl").read_text()
    assert "eyJsecret" not in text and "eyJapp" not in text and "whsec_x" not in text
    rec = json.loads(text.splitlines()[0])
    assert rec["how"] == "handled" and rec["reply_status"] == "accepted"


async def test_send_webhook(relay, dispatcher, tmp_path):
    c = RelayClient(
        URL, relay.key, dispatcher, log_dir=tmp_path, wait_s=0.1, transport=httpx.ASGITransport(app=create_app(relay))
    )
    res = await c.send_webhook("run_1", "wh_9", "progress", {"stage": "build"})
    await c.stop()
    assert res == {"received": True, "duplicate": False}
    assert relay.webhooks_sent[0]["type"] == "progress"


# --- 2026-12-16: health checks expired because calls on one relay key slow each other down ---------


def _record_order(relay: FakeRelay) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    orig = relay.run

    async def run(tool, a):
        if tool in ("endpoint_inbox_ack", "endpoint_reply"):
            seen.append((tool, a.get("message_id")))
        return await orig(tool, a)

    relay.run = run
    return seen


async def test_fast_item_is_replied_before_it_is_acked(relay, dispatcher, tmp_path):
    seen = _record_order(relay)
    mid = relay.push({"kind": "health", "deadline_ms": int(time.time() * 1000) + 5000})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: ("endpoint_inbox_ack", mid) in seen)
    await _stop(c, t)
    assert seen.index(("endpoint_reply", mid)) < seen.index(("endpoint_inbox_ack", mid))


async def test_slow_item_is_acked_while_still_being_handled(relay, dispatcher, tmp_path, monkeypatch):
    import harness.frontdoor.relay as relay_mod

    monkeypatch.setattr(relay_mod, "ACK_AFTER_S", 0.05)
    orig = dispatcher.call_tool

    async def slow(name, arguments):
        await asyncio.sleep(0.4)
        return await orig(name, arguments)

    dispatcher.call_tool = slow
    seen = _record_order(relay)
    mid = relay.push({"kind": "call", "tool": "submit_order", "arguments": {"order_id": "o1"}})
    c, t = await _running(relay, dispatcher, tmp_path)
    await _wait(lambda: relay.replies_for(mid))
    await _stop(c, t)
    assert seen.index(("endpoint_inbox_ack", mid)) < seen.index(("endpoint_reply", mid))
    assert len(dispatcher.calls) == 1


async def test_urgent_reply_holds_new_polls(relay, dispatcher, tmp_path):
    c = RelayClient(URL, relay.key, dispatcher, log_dir=tmp_path, transport=httpx.ASGITransport(app=create_app(relay)))
    assert c._quiet_ok.is_set()
    async with c._quiet():
        assert not c._quiet_ok.is_set()
        async with c._quiet():
            pass
        assert not c._quiet_ok.is_set()  # still one urgent reply in flight
    assert c._quiet_ok.is_set()
    await c.stop()


def test_urgency_reads_the_deadline_sim_hours_sends():
    from harness.frontdoor.relay import _is_urgent

    now_ms = int(time.time() * 1000)
    assert _is_urgent({"kind": "health", "deadline_ms": now_ms + 5000})
    assert not _is_urgent({"kind": "call", "deadline_ms": now_ms + 120_000})
    assert not _is_urgent({"kind": "call", "deadline": "2999-01-01T00:00:00+00:00"})
