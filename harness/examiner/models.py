"""Holdout check format, gate record and mutation records (PLAN.md D6).

Checks are black-box. They drive the candidate app's ``/deliver`` against a world double built only
from examiner-written fixtures, then assert over the recorded effects and responses. Each check
names the mold rules it ``covers``, so the gate can prove every active rule has at least one check.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- world double fixtures --------
class FixtureRead(_M):
    match: dict[str, Any] = Field(default_factory=dict, description="arg subset that selects this reply")
    returns: Any
    status: int = 200


class Fault(_M):
    tool: str
    status: int = 503
    times: int = Field(1, ge=1)
    after_calls: int = Field(0, ge=0)
    for_s: float | None = Field(
        None, gt=0, description="outage window in seconds from the first faulted call; overrides ``times``"
    )
    lost_reply: bool = Field(
        False, description="the call TAKES EFFECT, then the reply is lost (the client sees the error status)"
    )


class CapPool(_M):
    """A generic refusal rule: the sum of ``arg`` over accepted calls of ``tools`` whose args contain
    ``match`` may not exceed ``max``. Above it the call is refused with ``error`` (nothing recorded)."""

    tools: list[str] = Field(min_length=1)
    match: dict[str, Any] = Field(default_factory=dict)
    arg: str = "amount"
    max: int | float
    error: str = "exceeds_remaining"


class WorldSpec(_M):
    fixtures: dict[str, list[FixtureRead]] = Field(default_factory=dict, description="tool → replies")
    caps: dict[str, CapPool] = Field(default_factory=dict, description="generic refusal rules for mutating tools")
    faults: list[Fault] = Field(default_factory=list)


# ---------------------------------------------------------------- check ------------------------
class DeliveryStep(_M):
    kind: str
    virtual_now: datetime
    payload: dict[str, Any]
    request_id: str | None = Field(None, description="fixed id; omitted → generated per trial")
    repeat: int = Field(1, ge=1, description="send N times with the SAME request_id")
    concurrent: bool = False
    wait_s: float = Field(0, ge=0, le=120, description="real seconds to wait before sending this step")


class EffectExpect(_M):
    tool: str
    count: int = Field(ge=0)
    args: dict[str, Any] = Field(default_factory=dict, description="subset match on each call's args")


class Expect(_M):
    responses: list[dict[str, Any]] = Field(default_factory=list, description="per-step subset match")
    effects: list[EffectExpect] = Field(default_factory=list)
    no_effects: list[str] = Field(default_factory=list, description="tools that must not be called")
    final: dict[str, Any] = Field(
        default_factory=dict,
        description="assertions over the effect log: last_args {tool: subset}, text_contains {tool: [str]}, "
        "text_not_contains {tool: [str]}, sum_args {tool: {arg: total}}",
    )
    max_latency_s: float | None = None
    settle_s: float = Field(0, ge=0, le=120, description="poll effects up to N s after the last delivery")
    identical_repeats: bool = Field(False, description="every repeat of a step must get the identical response")


CheckClass = Literal[
    "positive",
    "negative",
    "boundary",
    "precedence",
    "post_change",
    "dup_request",
    "dup_event",
    "concurrent_dup",
    "outage_recover",
    "outage_deferred",
    "resend_new_id",
    "injection",
    "missing_identification",
    "unknown_kind",
    "property",
]


class Check(_M):
    check_id: str = Field(pattern=r"^C-[A-Za-z0-9_.-]+$")
    canary: str = Field(pattern=r"^VDH-CANARY-[0-9A-Z]{26}$")
    covers: list[str] = Field(min_length=1, description="mold rule ids")
    cls: CheckClass = Field(alias="class")
    money: bool = False
    k: int = Field(1, ge=1, description="trials; the gate requires k>=3 for money checks")
    rationale: str = Field(min_length=5, description="which rule text this check encodes (from the mold)")
    world: WorldSpec = Field(default_factory=WorldSpec)
    deliveries: list[DeliveryStep] = Field(min_length=1)
    expect: Expect
    origin: Literal["hand", "model", "template"] = Field(
        "hand", description="hand-written (trusted), examiner-model-written (disputable), or derived by template"
    )
    derived_from: str | None = Field(None, description="base check id of a template-derived check")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @model_validator(mode="after")
    def _money_k(self) -> Check:
        if self.money and self.k < 3:
            raise ValueError(f"{self.check_id}: money checks must run k>=3 trials (pass^k)")
        return self


# ---------------------------------------------------------------- results / gate ---------------
class TrialResult(_M):
    trial: int
    passed: bool
    label: str = Field("", description="'' for a plain trial, 'concurrent' for the concurrent duplicate run")
    failures: list[str] = Field(default_factory=list)
    duration_ms: int
    observed: list[dict[str, Any]] = Field(
        default_factory=list, description="effects of a failed trial (tool + args), examiner-side only"
    )


class CheckResult(_M):
    check_id: str
    covers: list[str]
    money: bool
    trials: list[TrialResult]
    cls: str | None = None

    @property
    def passed_all(self) -> bool:  # pass^k
        return all(t.passed for t in self.trials)


MutantStatus = Literal["killed", "survived", "equivalent", "timeout_killed", "invalid"]


class MutantRecord(_M):
    mutant_id: str
    kind: Literal["syntactic", "param", "semantic"]
    operator: str
    file: str
    line: int | None = None
    diff: str
    rule_tags: list[str] = Field(default_factory=list)
    status: MutantStatus
    killed_by: list[str] = Field(default_factory=list)
    equivalence_reason: str | None = None


class StaticFinding(_M):
    rule: Literal[
        "kernel_hash",
        "params_generated",
        "import_allowlist",
        "no_clock_in_domain",
        "no_literal_thresholds",
        "plant_inert",
    ]
    ok: bool
    detail: str = ""


class GateRecord(_M):
    gate_id: str
    product_id: str
    version: str
    commit_sha: str
    mold_version: str
    checks_commit: str | None
    check_set_sha256: str
    started_at: datetime
    ended_at: datetime
    static: list[StaticFinding]
    results: list[CheckResult]
    rule_coverage: dict[str, list[str]] = Field(description="rule id → passing check ids")
    uncovered_rules: list[str]
    money_checks_k: int
    mutation_score: Decimal | None
    semantic_mutants_killed: bool | None
    tier2: dict[str, Any] = Field(default_factory=dict)
    verdict: Literal["release", "reject", "release_degraded"]
    reasons: list[str]
    feedback_to_builder: list[str] = Field(
        default_factory=list, description="rule-level only: failing rule ids + mold-derived hints"
    )
