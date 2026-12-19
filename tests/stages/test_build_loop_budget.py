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
        ("gate.change.quick", "gate", "change"),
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


# ---------------------------------------------------------------- change: early switch -----------
def _change_svc(tmp_path, *, quick_unsafe=False):
    svc, repo, _notes, _, _ = make_svc(
        tmp_path, cost_per_builder_run=Decimal("0"), cap=None, gate_passes_when=lambda n, f: True
    )
    gates: list[dict] = []
    order: list[str] = []

    async def examine(**kw):
        order.append("examine")
        return {"checks": []}

    async def gate(*, release_dir, checks_dir, mold, stage, version, final, quick=False):
        gates.append({"dir": Path(checks_dir).name, "version": version, "quick": quick})
        order.append("gate.quick" if quick else "gate")
        unsafe = ["X-dup"] if quick and quick_unsafe else []
        return {"passed": True, "clean": not quick, "verdict": "release", "unsafe": unsafe, "feedback": []}

    svc.examine, svc.gate = examine, gate
    return svc, repo, gates, order


async def _change(svc, repo, tmp_path, on_ready):
    ck = tmp_path / "work" / "examiner" / "acme-desk-a1b2c3" / "checks"
    ck.mkdir(parents=True, exist_ok=True)
    (ck / "C-1.json").write_text("{}")
    mold = pl.Mold.model_validate(yaml.safe_load((FIX / "mold_min.yaml").read_text()))
    return await pl.change_full(
        svc,
        order_id="o1",
        sim_run_id="run",
        product_id="acme-desk-a1b2c3",
        mold=mold,
        repo=repo,
        issue="#1",
        version="1.2.0",
        on_ready=on_ready,
        later_version="1.2.1",
    )


async def test_change_goes_live_after_the_quick_gate_before_the_full_examination(tmp_path):
    svc, repo, _ = make_svc(tmp_path, cost_per_builder_run=Decimal("0"), cap=None, gate_passes_when=lambda n, f: True)[
        :3
    ]
    await _build(svc, tmp_path)
    svc, repo, gates, order = _change_svc(tmp_path)
    ready: list[tuple] = []

    async def on_ready(v, sha, gate):
        order.append("live")
        ready.append((v, sha))
        return True

    res = await _change(svc, repo, tmp_path, on_ready)
    assert ready == [("1.2.0", res.commit_sha)] and res.early
    assert gates[0] == {"dir": "acme-desk-a1b2c3__prechange", "version": "1.2.0", "quick": True}
    assert gates[1]["dir"] == "acme-desk-a1b2c3" and gates[1]["version"] == "1.2.1" and not gates[1]["quick"]
    assert order.index("live") < order.index("gate")  # live before the full gate


async def test_change_does_not_go_live_early_when_the_quick_gate_finds_money_unsafe(tmp_path):
    svc, repo, _ = make_svc(tmp_path, cost_per_builder_run=Decimal("0"), cap=None, gate_passes_when=lambda n, f: True)[
        :3
    ]
    await _build(svc, tmp_path)
    svc, repo, gates, _ = _change_svc(tmp_path, quick_unsafe=True)
    called: list[str] = []

    async def on_ready(v, sha, gate):
        called.append(v)
        return True

    res = await _change(svc, repo, tmp_path, on_ready)
    assert not called and not res.early and res.version == "1.2.0"
    assert [g["version"] for g in gates if not g["quick"]] == ["1.2.0"]


async def test_a_failing_early_switch_falls_back_to_the_full_path(tmp_path):
    svc, repo, _ = make_svc(tmp_path, cost_per_builder_run=Decimal("0"), cap=None, gate_passes_when=lambda n, f: True)[
        :3
    ]
    await _build(svc, tmp_path)
    svc, repo, _gates, _ = _change_svc(tmp_path)

    async def on_ready(v, sha, gate):
        raise RuntimeError("supervisor down")

    res = await _change(svc, repo, tmp_path, on_ready)
    assert not res.early and res.version == "1.2.0" and res.ok


async def test_debrief_feedback_reaches_the_first_builder_attempt(tmp_path):
    svc, repo, notes, _, _ = make_svc(
        tmp_path, cost_per_builder_run=Decimal("0"), cap=None, gate_passes_when=lambda n, f: True
    )
    prompts: list[str] = []
    inner = svc.claude

    async def claude(ws, prompt, **kw):
        prompts.append(prompt)
        return await inner(ws, prompt, **kw)

    svc.claude = claude
    fb = tmp_path / "fb.md"
    fb.write_text("## LK-1: graded wrong outcome\n")
    od = tmp_path / "order"
    od.mkdir()
    (od / "mold.json").write_text(json.dumps(yaml.safe_load((FIX / "mold_min.yaml").read_text()), default=str))
    await pl.build_new(
        svc,
        order_id="o1",
        sim_run_id="run",
        product_id="acme-desk-a1b2c3",
        order_dir=od,
        conversation=od / "none.jsonl",
        request_text="",
        order_meta={},
        feedback=[fb],
    )
    assert (repo.workspace / "FEEDBACK.md").read_text().startswith("## LK-1")
    assert "FEEDBACK.md" in prompts[0] and all("FEEDBACK.md" not in p for p in prompts[1:])
    assert any("FEEDBACK.md from 1 debrief" in n for n in notes)


def test_debrief_feedback_lookup_by_client_slug(tmp_path, monkeypatch):
    from harness.orders.service import debrief_feedback

    (tmp_path / "larkspur-pantry").mkdir()
    (tmp_path / "larkspur-pantry" / "r1.md").write_text("x")
    assert [p.name for p in debrief_feedback("Larkspur Pantry", tmp_path)] == ["r1.md"]
    monkeypatch.setenv("VDH_DEBRIEF_FEEDBACK", "0")
    assert debrief_feedback("Larkspur Pantry", tmp_path) == []
