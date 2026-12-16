import httpx
import pytest

from harness.world import client as client_mod
from harness.world.client import WorldClient, WorldError
from tests.fakes.fake_world import FakeWorld, create_app

URL = "http://world.test/mcp"


@pytest.fixture
def world() -> FakeWorld:
    return FakeWorld()


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    async def _sleep(_s):
        return None

    monkeypatch.setattr(client_mod.asyncio, "sleep", _sleep)


def make_client(world: FakeWorld, token: str, **kw) -> WorldClient:
    c = WorldClient(URL, token, **kw)
    # WorldClient has no transport hook; swap its private client for an in-process one
    c._http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(world)))
    return c


async def test_call_returns_structured_content(world):
    async with make_client(world, world.app_token) as c:
        res = await c.call("payments_get", {"order_id": "O-1"})
    assert res["remaining"] == 42000
    assert world.calls_to("payments_get")[0].token_kind == "app"


async def test_list_tools_respects_token(world):
    async with make_client(world, world.factory_token) as c:
        names = {t["name"] for t in await c.list_tools()}
    assert "mark_build_complete" in names
    assert "payments_refund" in names  # the factory token also reaches the practice copy of the services
    async with make_client(world, world.app_token) as c:
        app_names = {t["name"] for t in await c.list_tools()}
    assert "mark_build_complete" not in app_names and "payments_refund" in app_names


async def test_is_error_raises_world_error(world):
    async with make_client(world, world.app_token) as c:
        with pytest.raises(WorldError) as ei:
            await c.call("payments_refund", {"amount": 999999, "reason": "x", "order_id": "O-1",
                                             "idempotency_key": "k1"})
    assert "exceeds_remaining" in ei.value.message
    assert ei.value.tool == "payments_refund"


async def test_idempotent_write_returns_first_result(world):
    args = {"amount": 1000, "reason": "r", "order_id": "O-1", "idempotency_key": "k-same"}
    async with make_client(world, world.app_token) as c:
        first = await c.call("payments_refund", args)
        second = await c.call("payments_refund", args)
    assert first == second
    assert world.orders["O-1"]["refunded"] == 1000


async def test_503_is_retried(world):
    world.fail_next("helpdesk_get_ticket", 2)
    async with make_client(world, world.app_token, max_attempts=4) as c:
        t = await c.call("helpdesk_get_ticket", {"ticket_id": "T-1"})
    assert t["ticket_id"] == "T-1"
    assert len(world.calls_to("helpdesk_get_ticket")) == 3


async def test_503_gives_up_after_max_attempts(world):
    world.fail_next("helpdesk_get_ticket", 10)
    async with make_client(world, world.app_token, max_attempts=2) as c:
        with pytest.raises(WorldError) as ei:
            await c.call("helpdesk_get_ticket", {"ticket_id": "T-1"})
    assert ei.value.retryable


async def test_bad_bearer_rejected(world):
    async with make_client(world, "nope") as c:
        with pytest.raises(WorldError) as ei:
            await c.call("view")
    assert "401" in ei.value.message
    assert world.calls == []


async def test_factory_tool_refused_with_app_token(world):
    async with make_client(world, world.app_token) as c:
        with pytest.raises(WorldError):
            await c.call("mark_build_complete", {"release": {}})
