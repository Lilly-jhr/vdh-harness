"""Generate a product's ``app/domain/params.json`` from its mold (never hand- or model-edited).

params.json shape (read by the kernel and the domain through ``ctx.rule_set()``):
```
{"_kernel": {"approval_kinds": [...], "mutating_tools": [...], "timezone": "America/New_York"|null},
 "mold_version": "1.0.0",
 "rule_sets": [{"id": "rules-v1", "effective_from": null | iso, "params": {name: value, ...}}, ...],
 "approvals": {"limit_cents": int|null, "inclusive_at_limit": bool, "channel": str|null, ...},
 "replies": {"style": ..., "signature": ..., "cite_rules": bool},
 "escalation": {"status": ..., "triggers": [...]}}
```
Every rule's params are flattened into its rule set by name; the same name in two rules must carry the
same value (the mold is rejected otherwise). The approval limit is also exposed per rule set as
``approval_limit_cents`` so a change order can move it with an ``effective_from``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from harness.mold.models import Mold


class ParamsError(ValueError):
    pass


def build_params(mold: Mold, *, timezone: str | None = None) -> dict[str, Any]:
    sets: list[dict[str, Any]] = []
    for rs in mold.rule_sets:
        flat: dict[str, Any] = {}
        for rule in rs.rules:
            if rule.status != "active":
                continue
            for name, p in rule.params.items():
                if name in flat and flat[name] != p.value:
                    raise ParamsError(
                        f"rule set {rs.id}: param {name!r} has two values ({flat[name]!r} in an earlier "
                        f"rule, {p.value!r} in {rule.id})"
                    )
                flat[name] = p.value
        if mold.approvals and mold.approvals.limit_cents is not None:
            flat.setdefault("approval_limit_cents", mold.approvals.limit_cents)
        sets.append(
            {
                "id": rs.id,
                "effective_from": rs.effective_from.isoformat() if rs.effective_from else None,
                "applies_by": rs.applies_by.model_dump(),
                "params": flat,
                "rules": [
                    {"id": r.id, "title": r.title, "kind": r.kind, "precedence": r.precedence}
                    for r in rs.rules
                    if r.status == "active"
                ],
            }
        )
    approval_kinds = [mold.approvals.decision_kind] if mold.approvals and mold.approvals.decision_kind else []
    mutating = sorted(s.tool for s in mold.services if s.mutating and not s.idempotency_param)
    out: dict[str, Any] = {
        "_kernel": {"approval_kinds": approval_kinds, "mutating_tools": mutating, "timezone": timezone},
        "mold_version": mold.product.version,
        "rule_sets": sets,
    }
    if mold.approvals:
        out["approvals"] = mold.approvals.model_dump(exclude={"source", "default"})
    if mold.replies:
        out["replies"] = mold.replies.model_dump(exclude={"source", "default"})
    if mold.escalation:
        out["escalation"] = mold.escalation.model_dump(exclude={"source", "default"})
    out["money_tools"] = list(mold.guards.money_tools)
    return out


def write_params(mold: Mold, path: Path, *, timezone: str | None = None) -> dict[str, Any]:
    params = build_params(mold, timezone=timezone)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(params, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    return params


def add_rule_set(params: dict[str, Any], set_id: str, effective_from: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Fast path for a change order that only moves numbers: copy the latest rule set's params, apply
    ``changes`` and append it as a new rule set effective from ``effective_from``."""
    out = json.loads(json.dumps(params))
    latest = out["rule_sets"][-1]
    new = {
        "id": set_id,
        "effective_from": effective_from,
        "applies_by": latest.get("applies_by"),
        "params": {**latest["params"], **changes},
        "rules": latest.get("rules", []),
    }
    out["rule_sets"].append(new)
    return out
