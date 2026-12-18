"""Change-order fast path: the model's mapping is checked in code before it can ship."""

from harness.mold.params import add_rule_set
from harness.stages.change import check_plan

LATEST = {"window_days": 30, "approval_limit_cents": 25000, "late_credit_bonus_pct": 0, "channel": "refund-approvals"}


def test_numbers_only_change_takes_fast_path():
    p = check_plan(
        {
            "changes": {"approval_limit_cents": 15000, "late_credit_bonus_pct": 10},
            "needs_code": False,
            "new_logic": [],
            "summary": "limit and bonus",
        },
        LATEST,
    )
    assert p.changes == {"approval_limit_cents": 15000, "late_credit_bonus_pct": 10} and not p.needs_code


def test_unknown_param_wrong_type_or_new_logic_needs_code():
    assert check_plan({"changes": {"holiday_window": [1, 2]}, "needs_code": False}, LATEST).needs_code
    assert check_plan({"changes": {"window_days": "45"}, "needs_code": False}, LATEST).needs_code
    p = check_plan(
        {"changes": {"window_days": 45}, "needs_code": False, "new_logic": ["45 days only for Nov 15+"]}, LATEST
    )
    assert p.needs_code and p.changes == {"window_days": 45}
    assert check_plan("nope", LATEST).needs_code


def test_add_rule_set_keeps_old_and_dates_new():
    params = {"rule_sets": [{"id": "v1", "effective_from": None, "params": dict(LATEST), "rules": []}]}
    out = add_rule_set(params, "v2", "2026-12-14T20:00:00+00:00", {"approval_limit_cents": 15000})
    assert params["rule_sets"][0]["params"]["approval_limit_cents"] == 25000
    assert out["rule_sets"][1]["params"]["approval_limit_cents"] == 15000
    assert out["rule_sets"][1]["params"]["window_days"] == 30 and out["rule_sets"][1]["effective_from"]
