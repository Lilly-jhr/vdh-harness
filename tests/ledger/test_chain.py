import json
from datetime import timedelta
from decimal import Decimal
from multiprocessing import Process

import pytest
from pydantic import ValidationError

from harness.jsonutil import new_id, utcnow
from harness.ledger.models import ModelCall, StageRun
from harness.ledger.writer import GENESIS, Ledger, verify_file


def stage_row(**kw) -> StageRun:
    t = utcnow()
    base = dict(
        stage_run_id=new_id("sr"),
        harness_run_id="hr_test",
        stage="gate",
        harness="none",
        started_at=t,
        ended_at=t + timedelta(seconds=1),
        duration_ms=1000,
        outcome="ok",
        cost_usd=Decimal(0),
        cost_basis="none",
    )
    base.update(kw)
    return StageRun(**base)


def test_append_chains_and_verifies(tmp_path):
    lg = Ledger(tmp_path)
    a = lg.append(stage_row())
    b = lg.append(stage_row())
    assert a["prev_sha256"] == GENESIS
    assert b["prev_sha256"] == a["row_sha256"]
    rep = verify_file(tmp_path / "stage_runs.jsonl")
    assert rep.ok and rep.rows == 2


def test_edit_is_detected(tmp_path):
    lg = Ledger(tmp_path)
    for _ in range(3):
        lg.append(stage_row())
    p = tmp_path / "stage_runs.jsonl"
    lines = p.read_text().splitlines()
    row = json.loads(lines[1])
    row["duration_ms"] = 1
    lines[1] = json.dumps(row)
    p.write_text("\n".join(lines) + "\n")
    probs = verify_file(p).problems
    assert any("line 2: row_sha256 mismatch" in x for x in probs)


def test_deletion_is_detected(tmp_path):
    lg = Ledger(tmp_path)
    for _ in range(3):
        lg.append(stage_row())
    p = tmp_path / "stage_runs.jsonl"
    lines = p.read_text().splitlines()
    p.write_text("\n".join([lines[0], lines[2]]) + "\n")
    assert any("prev_sha256 does not match" in x for x in verify_file(p).problems)


def test_truncated_tail_reported_and_next_append_chains_from_last_good(tmp_path):
    lg = Ledger(tmp_path)
    first = lg.append(stage_row())
    p = tmp_path / "stage_runs.jsonl"
    with open(p, "a") as fh:
        fh.write('{"stage_run_id": "sr_partial", "harn')  # crash mid-write
    assert any("truncated" in x for x in verify_file(p).problems)
    nxt = lg.append(stage_row())
    assert nxt["prev_sha256"] == first["row_sha256"]
    probs = verify_file(p).problems
    assert probs == ["line 2: not valid JSON"]  # corruption stays visible, chain intact


def _writer(root, n):
    lg = Ledger(root)
    for _ in range(n):
        lg.append(stage_row())


def test_concurrent_writers_do_not_fork_the_chain(tmp_path):
    procs = [Process(target=_writer, args=(tmp_path, 25)) for _ in range(4)]
    for pr in procs:
        pr.start()
    for pr in procs:
        pr.join()
    rep = verify_file(tmp_path / "stage_runs.jsonl")
    assert rep.ok, rep.problems
    assert rep.rows == 100


def test_cost_basis_rules():
    with pytest.raises(ValidationError, match="unknown"):
        stage_row(cost_basis="unknown", cost_usd=Decimal("0.01"))
    with pytest.raises(ValidationError, match="price_ref"):
        stage_row(cost_basis="price_table", cost_usd=Decimal("0.01"))
    with pytest.raises(ValidationError, match="requires cost_usd = 0"):
        stage_row(cost_basis="free_tier", cost_usd=Decimal("0.5"))
    r = stage_row(cost_basis="unknown", cost_usd=None)
    assert r.cost_usd is None
    assert stage_row(cost_basis="gateway_reported", cost_usd=Decimal("0.1234567")).cost_usd == Decimal("0.123457")


def test_model_call_scope_links():
    t = utcnow()
    common = dict(
        call_id="mc_1",
        harness="direct",
        provider="p",
        model="m",
        base_url_kind="openai_compat",
        started_at=t,
        latency_ms=5,
        ok=True,
        cost_usd=Decimal(0),
        cost_basis="free_tier",
    )
    with pytest.raises(ValidationError, match="stage_run_id"):
        ModelCall(scope="build", **common)
    with pytest.raises(ValidationError, match="delivery_request_id"):
        ModelCall(scope="runtime", **common)
    ModelCall(scope="runtime", delivery_request_id="rq-1", **common)


def test_decimal_serialises_as_string(tmp_path):
    row = Ledger(tmp_path).append(stage_row(cost_basis="gateway_reported", cost_usd=Decimal("0.5")))
    line = (tmp_path / "stage_runs.jsonl").read_text()
    assert '"cost_usd":"0.500000"' in line
    assert row["cost_usd"] == "0.500000"
