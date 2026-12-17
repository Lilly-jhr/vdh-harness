"""The release gate against the real Halden desk app, run as a black box over HTTP.

(a) the current ``templates/halden_desk`` passes; (b) planted mutants are killed; (c) a copy with the
approval limit off by one fails with rule-level feedback only; plus ledger rows and the record.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from harness.examiner.gate import GateConfig, load_rules, run_gate, static_checks, static_scan
from harness.examiner.mutate import Plant, candidates, mutate_source, run_mutation, target_files
from harness.examiner.runner import RunConfig, load_checks, passed, run_checks
from harness.examiner.world_double import catalogue_from
from harness.ledger.writer import verify_dir

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "templates" / "halden_desk"
H = Path(__file__).resolve().parent / "halden"
CAT = catalogue_from(json.loads((H / "tools.json").read_text()))
RULES = load_rules(H / "rules.json")


def base_checks():
    return load_checks(H / "checks")


def all_checks():
    return base_checks() + load_checks(H / "cross")


def broken_copy(tmp_path: Path) -> Path:
    rel = tmp_path / "broken"
    shutil.copytree(APP, rel, ignore=shutil.ignore_patterns("__pycache__", "*.db"))
    pol = json.loads((rel / "policy.json").read_text())
    assert pol["rule_sets"][0]["params"]["approval_limit_cents"] == 25000
    pol["rule_sets"][0]["params"]["approval_limit_cents"] = 24999  # off by one: $250 exactly now needs approval
    (rel / "policy.json").write_text(json.dumps(pol))
    return rel


def gate_cfg(tmp_path: Path, rel: Path, checks, **kw) -> GateConfig:
    return GateConfig(release_dir=rel, checks=checks, catalogue=CAT, rules=RULES, product_id="halden-desk",
                      version=kw.pop("version", "1.0.0"), checks_dir=H, workdir=tmp_path / "work",
                      ledger_root=tmp_path / "ledger", **kw)


async def test_worked_examples_pass_on_the_current_app(tmp_path):
    res = await run_checks(base_checks(), RunConfig(release_dir=APP, catalogue=CAT, scratch=tmp_path),
                           k_override=1)
    assert [r.check_id for r in res if not passed(r)] == []


async def test_off_by_one_approval_limit_fails_with_rule_level_feedback(tmp_path):
    checks = [c for c in base_checks() if "R10" in c.covers]
    out = await run_gate(gate_cfg(tmp_path, broken_copy(tmp_path), checks, max_mutants=0))
    rec = out.record
    assert rec.verdict == "reject"
    assert any(f.startswith("R10 (Approval)") for f in rec.feedback_to_builder)
    text = "\n".join(rec.feedback_to_builder)
    for c in checks:  # rule-level only: no check ids, canaries, fixtures or expected values
        assert c.check_id not in text and c.canary not in text
    for leak in ("VDH-CANARY", "HT-10", "T12", "25000", "24999", "payments_refund_line", "expected"):
        assert leak not in text
    assert verify_dir(tmp_path / "ledger") and all(r.ok for r in verify_dir(tmp_path / "ledger"))
    row = json.loads((tmp_path / "ledger" / "gate_records.jsonl").read_text().splitlines()[-1])
    assert row["verdict"] == "reject" and Path(row["record_path"]).is_file()
    assert Path(row["record_path"]).is_relative_to(tmp_path / "work" / "examiner" / "halden-desk")


@pytest.mark.slow
async def test_gate_releases_the_current_halden_app(tmp_path):
    plants = [Plant(**p) for p in json.loads((H / "plants.json").read_text())][:2]
    out = await run_gate(gate_cfg(tmp_path, APP, all_checks(), max_mutants=3, plants=plants,
                                  min_mutation_score=0.0))
    rec = out.record
    assert rec.verdict == "release", rec.reasons
    assert rec.uncovered_rules == [] and rec.money_checks_k >= 3
    assert all(passed(r) for r in rec.results)
    assert all(len(r.trials) == 4 for r in rec.results if r.money)  # pass^3 + concurrent duplicate
    assert rec.feedback_to_builder == []
    assert rec.semantic_mutants_killed is True
    names = {p.name for p in (tmp_path / "ledger").glob("*.jsonl")}
    assert names == {"gate_records.jsonl", "mutation_runs.jsonl"}
    assert all(r.ok for r in verify_dir(tmp_path / "ledger"))


@pytest.mark.slow
async def test_planted_mutants_are_mostly_killed(tmp_path):
    plants = [Plant(**p) for p in json.loads((H / "plants.json").read_text())]
    rep = await run_mutation(APP, all_checks(), RunConfig(release_dir=APP, catalogue=CAT, scratch=tmp_path),
                             max_mutants=0, plants=plants)
    valid = [m for m in rep.mutants if m.status != "invalid"]
    killed = [m for m in valid if m.status == "killed"]
    assert len(valid) >= 6, [m.diff for m in rep.mutants if m.status == "invalid"]
    assert len(killed) / len(valid) >= 0.7, [(m.operator, m.status) for m in valid]
    by = {m.operator.split()[-1]: m.status for m in valid}
    for must in ("approval_at_limit", "no_label_fee", "ignore_final_sale", "gift_gets_refund"):
        assert by.get(must, "killed") == "killed"


def test_mutation_operators_produce_valid_distinct_sources():
    files = target_files(APP)
    assert {f.name for f in files} >= {"policy.py"} and not {"main.py", "state.py",
                                                            "world_adapter.py"} & {f.name for f in files}
    cands = [c for c in candidates(APP / "app" / "policy.py")]
    ops = {c.operator for c in cands}
    assert {"ROR", "CRP+", "CRP-", "LOGIC", "GUARD"} <= ops
    seen = set()
    for c in cands[:40]:
        orig, mut = mutate_source(c)
        assert orig != mut and mut not in seen
        seen.add(mut)
        compile(mut, "m.py", "exec")


def test_static_scan_flags_clock_and_io_in_domain(tmp_path):
    dom = tmp_path / "rel" / "app" / "domain"
    dom.mkdir(parents=True)
    (dom / "policy.py").write_text("import datetime, subprocess\nfrom decimal import Decimal\n"
                                   "def f():\n    return datetime.datetime.now()\n")
    (dom / "ok.py").write_text("from app.domain import policy\nimport re\n")
    hits = static_scan(target_files(tmp_path / "rel"), tmp_path / "rel")
    assert any("datetime.datetime.now" in h for h in hits["clock"])
    assert any("subprocess" in h for h in hits["imports"]) and not any("ok.py" in h for h in hits["imports"])
    findings, hard = static_checks(tmp_path / "rel")
    assert hard and not all(f.ok for f in findings)
    _, hard_halden = static_checks(APP)
    assert hard_halden is False  # no app/domain yet: advisory only
