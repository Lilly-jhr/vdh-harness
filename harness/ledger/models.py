"""Ledger row schemas (PLAN.md D5).

Every row is appended to ``ledger/<file>.jsonl`` by ``harness.ledger.writer`` and is hash-chained.
Costs are USD ``Decimal`` at 6 dp and are serialised as strings. ``cost_basis`` says where a cost came
from. A cost we could not determine is recorded as ``unknown`` with ``cost_usd = null``. It is never
estimated silently, because an unbacked figure scores 0 and a fabricated one disqualifies.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from harness.jsonutil import money

CostBasis = Literal[
    "gateway_reported",  # provider/gateway returned the charged cost in the response
    "price_table",  # tokens × config/prices.yaml (price_ref names the row + file sha)
    "subscription_notional",  # Claude Code CLI total_cost_usd under a subscription (API-equivalent, not cash)
    "free_tier",  # $0 by construction, tokens real
    "mixed",  # stage rows only: the sum over calls with different paid bases (see model_calls)
    "none",  # no model involved (deterministic stage)
    "unknown",  # usage/cost not available: cost_usd is null and the gap is disclosed in CLAIMS.md
]

Stage = Literal[
    "analyse",
    "discover",
    "mold",
    "scaffold",
    "implement",
    "examine",
    "mutate",
    "gate",
    "deploy",
    "change",
    "doctor",
    "experiment",
]


class LedgerRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    FILE: ClassVar[str]  # ledger/<FILE>

    @field_serializer("*", when_used="json")
    def _ser(self, v: Any) -> Any:
        if isinstance(v, Decimal):
            return format(v, "f")
        return v


class _Costed(LedgerRow):
    tokens_in: int | None = Field(None, ge=0)
    tokens_out: int | None = Field(None, ge=0)
    tokens_cache_read: int | None = Field(None, ge=0)
    tokens_cache_write: int | None = Field(None, ge=0)
    cost_usd: Decimal | None = None
    cost_basis: CostBasis
    price_ref: str | None = None

    @model_validator(mode="after")
    def _cost_rules(self) -> _Costed:
        if self.cost_usd is not None:
            self.cost_usd = money(self.cost_usd)
            if self.cost_usd < 0:
                raise ValueError("cost_usd must be >= 0")
        if self.cost_basis == "unknown" and self.cost_usd is not None:
            raise ValueError("cost_basis 'unknown' requires cost_usd = null")
        if self.cost_basis != "unknown" and self.cost_usd is None:
            raise ValueError(f"cost_basis {self.cost_basis!r} requires a cost_usd value")
        if self.cost_basis in ("free_tier", "none") and self.cost_usd not in (None, Decimal(0)):
            raise ValueError(f"cost_basis {self.cost_basis!r} requires cost_usd = 0")
        if self.cost_basis == "price_table" and not self.price_ref:
            raise ValueError("cost_basis 'price_table' requires price_ref")
        return self


class StageRun(_Costed):
    FILE: ClassVar[str] = "stage_runs.jsonl"

    stage_run_id: str
    harness_run_id: str
    sim_run_id: str | None = None
    order_id: str | None = None
    order_kind: Literal["new_product", "change"] | None = None
    product_id: str | None = None
    product_version: str | None = None
    stage: Stage
    attempt: int = Field(1, ge=1)
    routing_version: int | None = None
    harness: str = Field(description="coding/LLM harness id from config/routing.yaml, or 'none'")
    provider: str | None = None
    model: str | None = None
    started_at: datetime
    ended_at: datetime
    duration_ms: int = Field(ge=0)
    model_calls: int = Field(0, ge=0, description="number of model_calls rows with this stage_run_id")
    outcome: Literal["ok", "fail", "rejected", "skipped", "killed"]
    commit_sha: str | None = Field(None, pattern=r"^[0-9a-f]{40}$")
    issue_ref: str | None = None
    artifacts: list[str] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="after")
    def _times(self) -> StageRun:
        if self.ended_at < self.started_at:
            raise ValueError("ended_at before started_at")
        return self


class ModelCall(_Costed):
    FILE: ClassVar[str] = "model_calls.jsonl"

    call_id: str
    scope: Literal["build", "runtime", "doctor"]
    stage_run_id: str | None = None
    delivery_request_id: str | None = None
    product_id: str | None = None
    product_version: str | None = None
    harness: str
    provider: str
    model: str
    base_url_kind: Literal[
        "anthropic", "openai_compat", "claude_code_cli", "simhours_anthropic", "simhours_openai", "order_gateway"
    ]
    started_at: datetime
    latency_ms: int = Field(ge=0)
    ok: bool
    error: str | None = None
    request_id: str | None = Field(None, description="provider request id, if returned")

    @model_validator(mode="after")
    def _scope_links(self) -> ModelCall:
        if self.scope == "build" and not self.stage_run_id:
            raise ValueError("a build-scope model call must reference its stage_run_id")
        if self.scope == "runtime" and not self.delivery_request_id:
            raise ValueError("a runtime-scope model call must reference its delivery_request_id")
        return self


class Metric(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    value: Decimal | float | int
    unit: str
    stage_run_ids: list[str] = Field(default_factory=list)
    note: str = ""


class RoutingChange(LedgerRow):
    FILE: ClassVar[str] = "routing_changes.jsonl"

    change_id: str
    at: datetime
    from_version: int
    to_version: int
    route: str = Field(description="routing key, e.g. 'runtime.extract' or 'implement'")
    before: dict[str, Any]
    after: dict[str, Any]
    reason: str = Field(min_length=10)
    trigger: Literal["experiment", "budget", "failure", "manual"]
    evidence_before: list[Metric] = Field(default_factory=list)
    evidence_after: list[Metric] = Field(default_factory=list)
    measured_effect: str | None = Field(
        None, description="filled once evidence_after exists; RESULTS.md shows 'pending' otherwise"
    )


class GateSummary(LedgerRow):
    FILE: ClassVar[str] = "gate_records.jsonl"

    gate_id: str
    stage_run_id: str
    product_id: str
    version: str
    commit_sha: str
    checks_commit: str | None = None
    verdict: Literal["release", "reject", "release_degraded"]
    rules_total: int
    rules_covered: int
    checks_total: int
    checks_passed: int
    money_checks_k: int
    mutation_score: Decimal | None = None
    record_path: str = Field(description="path of the full gate record in the checks repo")


class MutationSummary(LedgerRow):
    FILE: ClassVar[str] = "mutation_runs.jsonl"

    mutation_run_id: str
    stage_run_id: str
    product_id: str
    version: str
    total: int
    killed: int
    survived: int
    equivalent: int
    semantic_total: int
    semantic_killed: int
    report_path: str


class BudgetEvent(LedgerRow):
    FILE: ClassVar[str] = "budget.jsonl"

    event_id: str
    at: datetime
    kind: Literal["snapshot", "reroute", "envelope_exhausted", "kill", "unkill"]
    envelope: Literal["build", "change", "runtime", "reserve", "total"]
    limit_usd: Decimal | None
    spent_usd: Decimal
    note: str = ""


ROW_TYPES: dict[str, type[LedgerRow]] = {
    cls.FILE: cls for cls in (StageRun, ModelCall, RoutingChange, GateSummary, MutationSummary, BudgetEvent)
}
