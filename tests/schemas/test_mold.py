from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from harness.mold.models import Mold

FIX = Path(__file__).resolve().parents[1] / "fixtures"


def load(name: str) -> dict:
    return yaml.safe_load((FIX / name).read_text())


def test_minimal_mold_validates_and_reports_defaults():
    m = Mold.model_validate(load("mold_min.yaml"))
    assert m.active_rule_ids() == ["W1", "W2"]
    labels = [label for label, _ in m.inline_defaults()]
    assert "W2" in labels and "Guards" in labels


def test_rule_without_source_or_default_is_rejected():
    with pytest.raises(ValidationError, match="neither source nor default"):
        Mold.model_validate(load("mold_no_source.yaml"))


def test_conversation_source_needs_persona_and_turn_ref():
    d = load("mold_min.yaml")
    d["rule_sets"][0]["rules"][0]["source"][0].pop("persona")
    with pytest.raises(ValidationError, match="must name the persona"):
        Mold.model_validate(d)
    d = load("mold_min.yaml")
    d["rule_sets"][0]["rules"][0]["source"][0]["ref"] = "ord-1.jsonl"
    with pytest.raises(ValidationError, match="#t"):
        Mold.model_validate(d)


def test_money_tool_must_be_declared_and_keyed():
    d = load("mold_min.yaml")
    d["guards"]["money_tools"] = ["pay_unknown"]
    with pytest.raises(ValidationError, match="undeclared service"):
        Mold.model_validate(d)
    d = load("mold_min.yaml")
    d["services"][0]["idempotency_param"] = None
    with pytest.raises(ValidationError, match="idempotency_param"):
        Mold.model_validate(d)


def test_duplicate_rule_ids_and_unordered_rule_sets_rejected():
    d = load("mold_min.yaml")
    d["rule_sets"][0]["rules"][1]["id"] = "W1"
    with pytest.raises(ValidationError, match="duplicate rule ids"):
        Mold.model_validate(d)
    d = load("mold_min.yaml")
    rs2 = dict(d["rule_sets"][0], id="policy-v0", effective_from="2026-12-10T00:00:00Z")
    rs3 = dict(d["rule_sets"][0], id="policy-v2", effective_from="2026-12-01T00:00:00Z")
    d["rule_sets"] = [d["rule_sets"][0], rs2, rs3]
    with pytest.raises(ValidationError, match="strictly increasing"):
        Mold.model_validate(d)


def test_change_mold_needs_parent_version():
    d = load("mold_min.yaml")
    d["orders"].append({**d["orders"][0], "order_id": "ord-2", "kind": "change"})
    with pytest.raises(ValidationError, match="parent_version"):
        Mold.model_validate(d)
    d["product"]["parent_version"] = "1.0.0"
    d["product"]["version"] = "1.1.0"
    Mold.model_validate(d)


def test_bad_semver_rejected():
    d = load("mold_min.yaml")
    d["product"]["version"] = "v1"
    with pytest.raises(ValidationError, match="semver"):
        Mold.model_validate(d)
