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


async def test_classifier_turns_qwen3_thinking_off_and_retries_once(monkeypatch):
    """Live rehearsal: with thinking on, classifying Halden's change took 58 s and timed out (25 s), so the
    fast path shipped no numbers. Thinking is now off, the timeout is 60 s, and a failed try is retried."""
    import json as _json

    import httpx

    from harness.stages import change as ch

    bodies, n = [], {"calls": 0}

    def handler(req):
        n["calls"] += 1
        bodies.append(_json.loads(req.content))
        if n["calls"] == 1:
            raise httpx.ReadTimeout("slow", request=req)
        plan = {"changes": {"approval_limit": 15000}, "needs_code": False, "new_logic": [], "summary": "limit"}
        return httpx.Response(200, json={"choices": [{"message": {"content": _json.dumps(plan)}}], "usage": {}})

    real = httpx.AsyncClient
    monkeypatch.setattr(ch.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    params = {"rule_sets": [{"id": "r1", "params": {"approval_limit": 25000}, "rules": []}]}
    plan, usage = await ch.classify_change(
        "limit to $150", params, base_url="https://x/v1", api_key="k", model="qwen3.8-flash"
    )
    assert plan.changes == {"approval_limit": 15000} and usage["ok"]
    assert all(b["enable_thinking"] is False for b in bodies) and n["calls"] == 2
