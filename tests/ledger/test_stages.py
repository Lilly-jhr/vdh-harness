import asyncio
import json
from decimal import Decimal

import pytest

from harness.jsonutil import new_id, utcnow
from harness.ledger.models import ModelCall, StageRun
from harness.ledger.stages import aggregate, stage_run, verify_ledger
from harness.ledger.writer import Ledger, row_hash
from harness.routing.providers import CallResult


def call(sr="x", basis="price_table", cost="0.010000", tin=100, tout=20, **kw) -> ModelCall:
    base = dict(
        call_id=new_id("mc"),
        scope="build",
        stage_run_id=sr,
        harness="native",
        provider="anthropic",
        model="claude-x",
        base_url_kind="anthropic",
        started_at=utcnow(),
        latency_ms=5,
        ok=True,
        tokens_in=tin,
        tokens_out=tout,
        tokens_cache_read=0,
        tokens_cache_write=0,
        cost_usd=None if cost is None else Decimal(cost),
        cost_basis=basis,
        price_ref="prices.yaml@abc#anthropic/claude-x" if basis == "price_table" else None,
    )
    base.update(kw)
    return ModelCall(**base)


async def test_stage_row_equals_sum_of_calls(tmp_path):
    led = Ledger(tmp_path)
    async with stage_run(
        "implement",
        harness_run_id="hr_1",
        order_id="o1",
        sim_run_id="run1",
        order_kind="new_product",
        product_id="p",
        product_version="1.0.0",
        harness="claude_code",
        provider="claude_code_cli",
        model="sonnet",
        ledger=led,
    ) as sr:
        sr.record(call(cost="0.010000"))
        sr.record(call(cost="0.002500", tin=7, tout=3))
        sr.commit_sha = "a" * 40
        sr.issue_ref = "#3"
        sr.artifacts.append("transcripts/x.jsonl")
    row = sr.row
    assert row["outcome"] == "ok" and row["cost_usd"] == "0.012500" and row["cost_basis"] == "price_table"
    assert row["tokens_in"] == 107 and row["tokens_out"] == 23 and row["model_calls"] == 2
    assert row["commit_sha"] == "a" * 40 and row["issue_ref"] == "#3"
    calls = led.read(ModelCall)
    assert {c["stage_run_id"] for c in calls} == {row["stage_run_id"]}
    chk = verify_ledger(tmp_path)
    assert chk.ok, chk.problems


async def test_exception_gives_fail_and_cancel_gives_killed(tmp_path):
    with pytest.raises(RuntimeError):
        async with stage_run("gate", harness_run_id="hr", ledger=tmp_path) as sr:
            raise RuntimeError("boom")
    assert sr.row["outcome"] == "fail" and "boom" in sr.row["note"]

    async def slow():
        async with stage_run("implement", harness_run_id="hr", ledger=tmp_path) as s:
            s.record(call(cost="0.5"))
            await asyncio.sleep(10)

    t = asyncio.create_task(slow())
    await asyncio.sleep(0.05)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    rows = Ledger(tmp_path).read(StageRun)
    assert rows[-1]["outcome"] == "killed" and rows[-1]["cost_usd"] == "0.500000"
    assert verify_ledger(tmp_path).ok


async def test_explicit_outcome_and_no_calls(tmp_path):
    async with stage_run("scaffold", harness_run_id="hr", ledger=tmp_path) as sr:
        sr.outcome = "skipped"
    assert sr.row["outcome"] == "skipped" and sr.row["cost_basis"] == "none" and sr.row["cost_usd"] == "0.000000"


def test_aggregate_bases():
    assert aggregate([call(basis="free_tier", cost="0"), call()])["cost_basis"] == "price_table"
    assert aggregate([call(basis="free_tier", cost="0")])["cost_basis"] == "free_tier"
    agg = aggregate([call(basis="gateway_reported", cost="0.1"), call()])
    assert agg["cost_basis"] == "mixed" and agg["cost_usd"] == Decimal("0.110000")
    unk = aggregate([call(basis="unknown", cost=None), call()])
    assert unk["cost_basis"] == "unknown" and unk["cost_usd"] is None
    assert aggregate([call(tin=None)])["tokens_in"] is None


async def test_record_callresult_from_claude_code(tmp_path):
    async with stage_run("mold", harness_run_id="hr", ledger=tmp_path) as sr:
        mc = sr.record(
            CallResult(
                provider="claude_code_cli",
                model="opus",
                base_url_kind="claude_code_cli",
                started_at=utcnow(),
                latency_ms=10,
                ok=True,
                tokens_in=5,
                tokens_out=6,
                cache_read=7,
                cache_write=8,
                reported_cost_usd=Decimal("0.0123"),
            )
        )
    assert mc.cost_basis == "subscription_notional" and mc.stage_run_id == sr.stage_run_id
    assert sr.row["cost_basis"] == "subscription_notional" and sr.row["tokens_cache_write"] == 8


async def test_verify_detects_tampering_mismatch_and_orphans(tmp_path):
    async with stage_run("implement", harness_run_id="hr", ledger=tmp_path) as sr:
        sr.record(call(cost="0.010000"))
    Ledger(tmp_path).append(call(sr="sr_orphan"))
    chk = verify_ledger(tmp_path)
    assert chk.ok and any("sr_orphan" in w for w in chk.warnings)

    # a stage row whose totals do not match its calls (re-hashed, so only the sum check catches it)
    p = tmp_path / "stage_runs.jsonl"
    rows = [json.loads(x) for x in p.read_text().splitlines()]
    rows[0]["cost_usd"] = "0.020000"
    rows[0]["row_sha256"] = row_hash(rows[0])
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    chk = verify_ledger(tmp_path)
    assert any("cost_usd=0.020000 != sum over calls 0.010000" in x for x in chk.problems)

    # an edit without re-hashing breaks the chain
    rows[0]["note"] = "edited"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert any("row_sha256 mismatch" in x for x in verify_ledger(tmp_path).problems)
