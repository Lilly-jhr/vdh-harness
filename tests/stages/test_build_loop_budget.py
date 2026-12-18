"""The build loop end to end with stand-ins: a builder that tampers with protected files is undone, and
the per-order spend cap makes the current attempt the last one (the gate judges it as final)."""

from __future__ import annotations

import contextlib
import json
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from harness.stages import pipeline as pl

FIX = Path(__file__).resolve().parents[1] / "fixtures"


class FakeRepo:
    def __init__(self, ws: Path):
        self.workspace, self.url, self.commits, self.pushed = ws, "https://example.invalid/repo", 0, False

    async def issue(self, title, body, labels):
        return "#1"

    async def commit(self, message, *, issue_ref, stage_run_id):
        self.commits += 1
        return f"sha{self.commits}"

    async def push(self):
        self.pushed = True


class St:
    id = "sr_test"

    def __init__(self, log):
        self.log = log

    def note(self, t):
        self.log.append(t)

    def fail(self, t):
        self.log.append("FAIL " + t)

    def add_runs(self, runs):
        pass

    def set_commit(self, sha, issue):
        pass


def make_svc(tmp_path, *, cost_per_builder_run, cap, gate_passes_when):
    repo = FakeRepo(tmp_path / "ws")
    notes: list[str] = []
    finals: list[bool] = []
    builds: list[int] = []
    svc: pl.Services

    async def claude(ws, prompt, *, model, max_turns, timeout_s, purpose):
        builds.append(1)
        params = ws / "app" / "domain" / "params.json"
        params.write_text(json.dumps({"tampered": True}))  # must be undone by the guard
        svc.spent["o1"] = svc.spent.get("o1", Decimal(0)) + cost_per_builder_run
        return {}

    async def repo_for(pid):
        return repo

    @contextlib.asynccontextmanager
    async def stage(name, **kw):
        yield St(notes)

    async def examine(**kw):
        return {"checks": []}

    async def gate(*, release_dir, checks_dir, mold, stage, version, final):
        finals.append(final)
        assert json.loads((release_dir / "app" / "domain" / "params.json").read_text()) != {"tampered": True}
        ok = gate_passes_when(len(finals), final)
        return {"passed": ok, "clean": False, "verdict": "release_degraded" if ok else "reject", "feedback": ["x"]}

    svc = pl.Services(
        claude=claude,
        repo_for=repo_for,
        stage=stage,
        examine=examine,
        gate=gate,
        max_order_usd=cap,
    )
    return svc, repo, notes, finals, builds


async def _build(svc, tmp_path):
    od = tmp_path / "order"
    od.mkdir()
    (od / "mold.json").write_text(json.dumps(yaml.safe_load((FIX / "mold_min.yaml").read_text()), default=str))
    return await pl.build_new(
        svc,
        order_id="o1",
        sim_run_id="run",
        product_id="acme-desk-a1b2c3",
        order_dir=od,
        conversation=od / "none.jsonl",
        request_text="",
        order_meta={},
    )


@pytest.fixture(autouse=True)
def _workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))


async def test_spend_cap_makes_the_current_attempt_final(tmp_path):
    svc, repo, notes, finals, builds = make_svc(
        tmp_path,
        cost_per_builder_run=Decimal("20"),
        cap=Decimal("30"),
        gate_passes_when=lambda n, final: final,  # like the advisory gate: degraded release only when final
    )
    res = await _build(svc, tmp_path)
    assert builds == [1, 1] and finals == [False, True]  # attempt 2 pushed spend past $30: last, judged as final
    assert res.ok and repo.pushed
    assert any("reached the cap" in n for n in notes)
    assert any("protected files" in n for n in notes)


async def test_without_a_cap_the_loop_runs_its_three_attempts(tmp_path):
    svc, _, notes, finals, builds = make_svc(
        tmp_path, cost_per_builder_run=Decimal("20"), cap=None, gate_passes_when=lambda n, final: final
    )
    res = await _build(svc, tmp_path)
    assert len(builds) == 3 and finals == [False, False, True] and res.ok
    assert not any("reached the cap" in n for n in notes)


def test_make_services_reads_the_cap(monkeypatch):
    from harness.stages.services import make_services

    monkeypatch.setenv("VDH_MAX_ORDER_USD", "12.5")
    assert make_services(harness_run_id="t", rehearsal=True).max_order_usd == Decimal("12.5")
    monkeypatch.setenv("VDH_MAX_ORDER_USD", "none")
    assert make_services(harness_run_id="t", rehearsal=True).max_order_usd is None


@pytest.mark.asyncio
async def test_real_stage_adds_its_model_cost_to_the_order_spend(tmp_path, monkeypatch):
    """The live check run crashed here: the stage context must count spend without failing the stage."""
    from harness.stages.services import make_services

    monkeypatch.setenv("VDH_MAX_ORDER_USD", "30")
    svc = make_services(harness_run_id="hr_test", rehearsal=True, ledger=tmp_path / "ledger")
    for _ in range(2):
        async with svc.stage(
            "discover", order_id="o1", sim_run_id="s1", product_id="p1", product_version="1.0.0", model=None
        ) as st:
            st.add_call(
                {"model": "qwen3.6-plus", "ok": True, "tokens_in": 1_000_000, "tokens_out": 0, "latency_ms": 5},
                provider="dashscope",
            )
    assert svc.spent["o1"] == Decimal("1.00")  # 2 x 1M input tokens at $0.50
    assert not svc.over_budget("o1")


@pytest.mark.parametrize(
    ("step", "stage", "kind"),
    [
        ("implement.change", "implement", "change"),
        ("examine.change", "examine", "change"),
        ("gate.change", "gate", "change"),
        ("change.classify", "change", "change"),
        ("change.fast", "change", "change"),
        ("discover", "discover", "new_product"),
    ],
)
async def test_every_step_name_the_pipeline_uses_is_accepted_by_the_ledger(tmp_path, step, stage, kind):
    """The check run's change order died here: "change.classify" is not a ledger stage."""
    from harness.stages.services import make_services

    svc = make_services(harness_run_id="hr_test", rehearsal=True, ledger=tmp_path / "ledger")
    async with svc.stage(step, order_id="o1", sim_run_id="s1", product_id="p1", product_version="1.1.0", model=None):
        pass
    rows = [json.loads(x) for x in (tmp_path / "ledger" / "stage_runs.jsonl").read_text().splitlines()]
    assert (rows[-1]["stage"], rows[-1]["order_kind"]) == (stage, kind)
