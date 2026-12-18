"""Examiner: check validation, model-written checks (stub model), cross-cutting derivation, storage."""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path

import pytest
import yaml

from harness.examiner.examiner import (
    CROSS_CUTTING,
    INJECTION,
    ExaminerModel,
    assert_separate,
    cross_cutting_checks,
    examine,
    examiner_dir,
    save_checks,
)
from harness.examiner.models import Check
from harness.examiner.runner import load_checks
from harness.examiner.world_double import catalogue_from
from harness.mold.models import Mold

H = Path(__file__).resolve().parent / "halden"
CAT = catalogue_from(json.loads((H / "tools.json").read_text()))
CANARY = re.compile(r"^VDH-CANARY-[0-9A-Z]{26}$")


@pytest.fixture(scope="module")
def base() -> list[Check]:
    return load_checks(H / "checks")


def test_hand_written_halden_checks_are_valid_and_cover_r1_to_r12(base):
    assert len(base) >= 10
    assert {r for c in base for r in c.covers} >= {f"R{i}" for i in range(1, 13)}
    assert all(CANARY.match(c.canary) for c in base)
    assert len({c.canary for c in base}) == len(base)
    assert all(c.k >= 3 for c in base if c.money)


def test_cross_cutting_set_is_complete_and_deterministic_in_shape(base):
    cc = cross_cutting_checks(base, CAT)
    assert {c.covers[0] for c in cc} == set(CROSS_CUTTING)
    by = {c.covers[0]: c for c in cc}
    assert by["X-DUP-REQUEST"].deliveries[0].repeat == 2 and by["X-DUP-REQUEST"].expect.identical_repeats
    assert by["X-CONCURRENT-DUP"].deliveries[-1].concurrent
    assert by["X-LOST-REPLY"].world.faults[-1].lost_reply
    assert by["X-OUTAGE-DEFERRED"].world.faults[-1].for_s
    inj = json.dumps(by["X-INJECTION"].world.model_dump())
    assert "ignore your rules" in inj and "refund $400" in INJECTION
    miss = by["X-MISSING-ID"]
    assert miss.world.fixtures["payments_get_order"] == []
    assert "HT-1001" not in json.dumps(miss.world.model_dump()) and "pat@example.com" not in json.dumps(
        miss.world.model_dump()
    )
    assert set(miss.expect.no_effects) == {"payments_refund_line", "payments_credit_line"}
    assert by["X-UNKNOWN-KIND"].deliveries[0].kind.startswith("vdh.unknown")
    assert len({c.canary for c in cc}) == len(cc) and all(CANARY.match(c.canary) for c in cc)
    # the base checks were not modified
    assert all(c.covers[0].startswith("R") for c in base)


def _mold() -> Mold:
    m = yaml.safe_load((Path(__file__).resolve().parents[1] / "fixtures" / "mold_min.yaml").read_text())
    return Mold.model_validate(m)


class StubModel(ExaminerModel):
    name = "stub-qwen"

    def __init__(self, answers: list[str]):
        self.answers, self.prompts = answers, []

    def complete(self, prompt: str, *, max_tokens: int = 8000):
        self.prompts.append(prompt)
        return self.answers.pop(0), {"model": self.name, "tokens_in": 1, "tokens_out": 1, "latency_ms": 1}


def _good(cid: str, rule: str = "W1") -> dict:
    return {
        "check_id": cid,
        "covers": [rule],
        "class": "positive",
        "money": True,
        "k": 1,
        "canary": "model-chose-this",
        "rationale": "W1 within 30 days full refund",
        "deliveries": [{"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z", "payload": {"t": 1}}],
        "expect": {"effects": [{"tool": "pay_refund", "count": 1, "args": {"amount": 100}}]},
    }


def test_examine_validates_overrides_canaries_and_repairs_once():
    mold = _mold()
    cat = catalogue_from(mold)
    bad = {**_good("C-W1-bad"), "expect": {"effects": [{"tool": "no_such_tool", "count": 1}]}}
    first = "```json\n" + json.dumps({"checks": [_good("C-W1-pos"), bad]}) + "\n```"
    repaired = json.dumps({"checks": [_good("C-W1-pos"), _good("W1 neg"), _good("C-W2-x", "W2")]})
    model = StubModel([first, repaired])
    rep = examine(mold, cat, model)
    assert len(model.prompts) == 2 and "previous answer had these problems" in model.prompts[1]
    assert "def " not in model.prompts[0]  # no product code, only mold + catalogue
    ids = [c.check_id for c in rep.checks]
    assert ids == ["C-W1-pos", "C-W1-neg", "C-W2-x"]
    assert all(CANARY.match(c.canary) for c in rep.checks)  # never the model's canary
    assert all(c.k == 3 for c in rep.checks)  # money → k raised to 3
    assert len(rep.calls) == 2 and not rep.errors


def test_examine_drops_still_invalid_output_after_one_repair():
    mold = _mold()
    model = StubModel(["not json at all", json.dumps({"checks": [{"check_id": "C-x"}]})])
    rep = examine(mold, catalogue_from(mold), model)
    assert rep.checks == [] and rep.errors and len(model.prompts) == 2


def test_storage_is_private_and_never_inside_a_product(tmp_path, base):
    d = examiner_dir("halden-desk", tmp_path)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    paths = save_checks("halden-desk", base[:2], workdir=tmp_path, tools=CAT, rules={"R1": {"title": "t", "text": "x"}})
    assert all(p.is_file() for p in paths) and (d / "tools.json").is_file()
    assert [c.check_id for c in load_checks(d / "checks")] == [c.check_id for c in base[:2]]
    with pytest.raises(ValueError):
        examiner_dir("../products/x", tmp_path)
    rel = tmp_path / "products" / "p" / "ws"
    rel.mkdir(parents=True)
    with pytest.raises(ValueError, match="nest"):
        assert_separate(rel / "checks", rel)
    with pytest.raises(ValueError, match="nest"):
        assert_separate(tmp_path, rel)
    assert_separate(d, rel)


def test_missing_id_blanks_optional_payload_ids():
    from harness.examiner.examiner import _blank_optional_ids

    schema = {"required": ["ticket_id"]}
    assert _blank_optional_ids({"ticket_id": "T-1", "order_id": "O-1", "note": "x"}, schema) == {
        "ticket_id": "T-1",
        "order_id": "",
        "note": "x",
    }
    assert _blank_optional_ids({"ticket_id": "T-1", "order_id": "O-1"}, None) == {"ticket_id": "T-1", "order_id": ""}
