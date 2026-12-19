"""Kernel engine: exactly-once plans, approvals (twice, early, rejected), outages, read-only domain world."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from conftest import FakeWorld

PARAMS = {
    "_kernel": {},
    "rule_sets": [
        {"id": "v1", "effective_from": None, "params": {"limit_cents": 10000}},
        {"id": "v2", "effective_from": "2026-12-15T00:00:00Z", "params": {"limit_cents": 4000}},
    ],
}


def make_domain(k):
    c = k.contract

    def entity_of(d):
        return f"case:{d.payload.get('case_id')}" if d.payload.get("case_id") else None

    async def decide(d, ctx):
        if d.kind == "schedule.tick":
            return c.Outcome("handled", "tick")
        case = await ctx.world.read("get_case", {"case_id": d.payload["case_id"]})
        rs, p = ctx.rule_set()
        amt = case["owed_cents"]
        pay = c.Step(
            id="pay",
            tool="pay",
            args={"case_id": case["id"], "amount": amt},
            scope=f"case:{case['id']}",
            money_cents=amt,
        )
        note = c.Step(id="note", tool="note", args={"case_id": case["id"], "text": "paid"}, optional=True)
        if amt > p["limit_cents"]:
            return c.Plan(
                entity="",
                summary=f"R1: pay {amt}",
                rules=["R1"],
                rule_set=rs,
                approval=c.Approval(
                    request=c.Step(id="approval", tool="ask_approval", args={"amount": amt, "subject": case["id"]}),
                    amount_cents=amt,
                ),
                post=[pay, note],
                on_rejected=[c.Step(id="note-rej", tool="note", args={"case_id": case["id"], "text": "rejected"})],
            )
        return c.Plan(entity="", summary=f"R1: pay {amt}", rules=["R1"], rule_set=rs, post=[pay, note])

    return SimpleNamespace(entity_of=entity_of, decide=decide)


def engine(k, world, tmp_path, version="1.0.0", domain=None):
    return k.engine.Engine(
        k.world.World(world),
        k.state.State(tmp_path / "s.db"),
        PARAMS,
        domain or make_domain(k),
        product_id="p1",
        version=version,
        log_dir=tmp_path / "logs",
    )


def deliv(rid, case, kind="case.opened", now="2026-12-14T10:00:00Z", **payload):
    return {"request_id": rid, "kind": kind, "virtual_now": now, "payload": {"case_id": case, **payload}}


def run(coro):
    return asyncio.run(coro)


def test_pays_once_and_repeats_return_first_answer(kapp, tmp_path):
    w = FakeWorld()
    e = engine(kapp, w, tmp_path)
    r1 = run(e.handle(deliv("r1", "C1")))
    r2 = run(e.handle(deliv("r1", "C1")))
    r3 = run(e.handle(deliv("r2", "C1")))  # same case under a new id
    assert r1["status"] == "handled" and r2 == r1
    assert "already handled" in r3["summary"]
    assert len(w.writes("pay")) == 1 and w.writes("pay")[0]["amount"] == 5000
    assert w.writes("pay")[0]["idempotency_key"].startswith("vdh-")


def test_approval_twice_pays_once_and_rejection_pays_nothing(kapp, tmp_path):
    w = FakeWorld()
    e = engine(kapp, w, tmp_path)
    r = run(e.handle(deliv("r1", "C2")))
    assert r["status"] == "deferred" and not w.writes("pay")
    ev = {
        "request_id": "a1",
        "kind": "approval.decided",
        "virtual_now": "2026-12-14T10:05:00Z",
        "payload": {"event_id": "evt_1", "approval_id": "ap_1", "decision": "approved"},
    }
    run(e.handle(ev))
    run(e.handle({**ev, "request_id": "a2"}))  # same event, new delivery id
    assert len(w.writes("pay")) == 1 and w.writes("pay")[0]["amount"] == 30000

    w2 = FakeWorld()
    e2 = engine(kapp, w2, tmp_path / "b")
    run(e2.handle(deliv("r1", "C2")))
    out = run(e2.handle({**ev, "payload": {**ev["payload"], "decision": "rejected"}}))
    assert not w2.writes("pay") and any(a["text"] == "rejected" for a in w2.writes("note"))
    assert "rejected" in out["summary"]


def test_rule_set_follows_virtual_now(kapp, tmp_path):
    w = FakeWorld()
    e = engine(kapp, w, tmp_path)
    r = run(e.handle(deliv("r1", "C1", now="2026-12-16T10:00:00Z")))  # v2 limit 40.00 < 50.00
    assert r["status"] == "deferred" and not w.writes("pay")


def test_outage_defers_then_job_finishes_with_same_key(kapp, tmp_path):
    w = FakeWorld()
    w.fail["pay"] = 1
    e = engine(kapp, w, tmp_path)
    r = run(e.handle(deliv("r1", "C1")))
    assert r["status"] == "deferred" and not w.writes("pay")
    e.s.db.execute("UPDATE jobs SET next_at=0")
    assert run(e.run_due_jobs()) == 1
    assert len(w.writes("pay")) == 1


def test_domain_cannot_write_through_ctx_world(kapp, tmp_path):
    w = FakeWorld()

    async def decide(d, ctx):
        await ctx.world.read("pay", {"case_id": "C1", "amount": 1})
        raise AssertionError("unreachable")

    e = engine(kapp, w, tmp_path, domain=SimpleNamespace(entity_of=lambda d: None, decide=decide))
    r = run(e.handle(deliv("r1", "C1")))
    assert not w.writes("pay") and "PermissionError" in r["summary"]


def test_money_step_must_be_positive_int(kapp, tmp_path):
    c = kapp.contract
    w = FakeWorld()

    async def decide(d, ctx):
        bad = c.Step(id="pay", tool="pay", args={"amount": -5}, money_cents=-5)
        return c.Plan(entity="", summary="bad", post=[bad])

    e = engine(kapp, w, tmp_path, domain=SimpleNamespace(entity_of=lambda d: "x", decide=decide))
    run(e.handle(deliv("r1", "C1")))
    assert not w.writes("pay")


def test_guard_can_lower_or_skip_payment(kapp, tmp_path):
    c = kapp.contract
    w = FakeWorld()
    base = make_domain(kapp)

    async def guard(step, plan, ctx):
        case = await ctx.world.read("get_case", {"case_id": step.args["case_id"]})
        cap = case["owed_cents"] - 1000
        return c.Step(**{**step.__dict__, "args": {**step.args, "amount": cap}, "money_cents": cap})

    e = engine(kapp, w, tmp_path, domain=SimpleNamespace(entity_of=base.entity_of, decide=base.decide, guard=guard))
    run(e.handle(deliv("r1", "C1")))
    assert w.writes("pay")[0]["amount"] == 4000


@pytest.mark.parametrize(
    "payload,expect",
    [
        ({"event_id": "e", "approval_id": "a", "decision": "approved"}, ("e", "a", "approved")),
        ({"webhook_id": "w", "data": {"approval_id": "a", "status": "denied"}}, ("w", "a", "rejected")),
        ({"approval": {"id": "a", "approved": True}}, (None, "a", "approved")),
    ],
)
def test_parse_approval_event(kapp, payload, expect):
    assert kapp.engine.parse_approval_event(payload) == expect


def test_util_money_and_days(kapp):
    u = kapp.util
    assert u.to_cents("$12.50") == 1250 and u.to_cents(1250) == 1250 and u.to_cents(12, "major") == 1200
    assert u.pct_of(15200, 10) == 1520 and u.ratio_of(12000, 6000, 14000) == 5143
    assert u.days_between("2026-11-28", "2026-12-14T08:40:00-05:00") == 16
    assert u.days_between("2026-12-01", "2026-12-15T23:30:00-05:00", "America/New_York") == 14
    assert u.dollars(41200) == "$412.00"


def test_llm_validate_requires_quotes(kapp):
    v = kapp.llm.validate
    fields = {"injury": {"type": "bool", "quote": True}, "wants": {"type": "enum", "values": ["refund", "other"]}}
    text = "The stove flared up and I burned my hand. Refund please."
    assert v(fields, {"injury": True, "injury_quote": "burned my hand", "wants": "refund"}, text)["injury"] is True
    assert v(fields, {"injury": True, "injury_quote": "broke my leg", "wants": "cash"}, text) == {
        "injury": None,
        "wants": None,
    }


def test_money_freeze_blocks_payments(kapp, tmp_path, monkeypatch):
    monkeypatch.setenv("VDH_MONEY_FREEZE", "1")
    w = FakeWorld()
    e = engine(kapp, w, tmp_path)
    run(e.handle(deliv("r1", "C1")))
    assert not w.writes("pay")


def test_redrive_runs_jobs_concurrently_and_pays_each_once(kapp, tmp_path, monkeypatch):
    """A stalled world must not make the re-drive serial: 8 slow jobs finish in about one job's time."""
    import time

    w = FakeWorld()
    for i in range(8):
        w.cases[f"K{i}"] = {"id": f"K{i}", "owed_cents": 1000}
    base = make_domain(kapp)

    async def slow_decide(d, ctx):
        await asyncio.sleep(0.3)  # a slow world read
        return await base.decide(d, ctx)

    monkeypatch.setenv("VDH_JOB_WORKERS", "8")
    e = engine(kapp, w, tmp_path, domain=SimpleNamespace(entity_of=base.entity_of, decide=slow_decide))
    for i in range(8):
        e.s.add_job(deliv(f"r{i}", f"K{i}"), "outage", delay_s=0)
    e.s.db.execute("UPDATE jobs SET next_at=0")
    t0 = time.monotonic()
    assert run(e.run_due_jobs()) == 8
    assert time.monotonic() - t0 < 1.5  # serial would take >= 2.4 s
    assert sorted(p["case_id"] for p in w.writes("pay")) == [f"K{i}" for i in range(8)]
    assert run(e.run_due_jobs()) == 0  # nothing left, nothing paid twice
    assert len(w.writes("pay")) == 8


def test_run_ended_drops_every_queued_job(kapp, tmp_path):
    """Once the world says the run is over, no queued job calls it again (Sim Hours: stop using the token)."""

    w = FakeWorld()
    e = engine(kapp, w, tmp_path)
    for i in range(3):
        e.s.add_job(deliv(f"r{i}", "C1"), "outage", delay_s=0)
    e.s.db.execute("UPDATE jobs SET next_at=0")

    async def boom(raw):
        raise RuntimeError('teamchat_request_approval: {"error":{"code":"run_ended","message":"the run has ended"}}')

    e.process = boom
    assert run(e.run_due_jobs()) == 0
    assert e.s.db.execute("SELECT count(*) FROM jobs WHERE done=0").fetchone()[0] == 0
    assert kapp.engine.run_over("HTTP 401: expired") and not kapp.engine.run_over("HTTP 500")


def test_decision_on_a_failed_read_is_deferred_not_trusted(kapp, tmp_path):
    """Domain code that swallows an outage ("ticket unknown") must not answer: the kernel defers and re-drives."""
    c = kapp.contract
    w = FakeWorld()
    w.fail["get_case"] = 1
    base = make_domain(kapp)

    async def swallowing(d, ctx):
        try:
            await ctx.world.read("get_case", {"case_id": d.payload["case_id"]})
        except Exception:
            return c.Outcome("handled", "case unknown; no action")
        return await base.decide(d, ctx)

    e = engine(kapp, w, tmp_path, domain=SimpleNamespace(entity_of=base.entity_of, decide=swallowing))
    r = run(e.handle(deliv("r1", "C1")))
    assert r["status"] == "deferred" and not w.writes("pay")
    e.s.db.execute("UPDATE jobs SET next_at=0")
    assert run(e.run_due_jobs()) == 1
    assert len(w.writes("pay")) == 1  # decided again once the read worked, and paid once
