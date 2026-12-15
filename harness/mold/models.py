"""The mold: the versioned description a product is built from (PLAN.md D3).

Invariant enforced here: **every leaf decision carries provenance**. That means either ``source``
(one or more quotes from a logged conversation, the client request, or the brief) or ``default``
(our own choice, with a reason, marked as such). A mold that breaks this does not validate. That is
the "every default marked, each decision carrying its reason" bar of the Final 3 rubric.

Cross-file checks (does the quoted text really occur in conversations/…?) live in
``harness.mold.validate``. This module only checks the mold's internal consistency.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MOLD_SCHEMA_ID = "vdh.mold/1"
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# ----------------------------------------------------------------------------- provenance -------
class Source(_Strict):
    """Where a fact came from."""

    kind: Literal["conversation", "request", "brief", "view", "tool_schema", "practice_probe"] = "conversation"
    # conversation: "<order_id>.jsonl#t<turn>"; request/brief: "<order_id>"; tool_schema: tool name
    ref: str
    persona: str | None = None
    quote: str = Field(min_length=1, description="Verbatim text from the referenced record.")

    @model_validator(mode="after")
    def _conversation_needs_persona(self) -> Source:
        if self.kind == "conversation":
            if self.persona is None:
                raise ValueError("a conversation source must name the persona who answered")
            if "#t" not in self.ref:
                raise ValueError("a conversation source ref must look like '<order_id>.jsonl#t<turn>'")
        return self


class Default(_Strict):
    """A gap nobody filled, closed by the harness's own choice."""

    reason: str = Field(min_length=8)
    alternatives: list[str] = Field(default_factory=list)
    confirm_question: str | None = Field(
        default=None, description="What we would ask the client to confirm this default."
    )
    asked: bool = Field(False, description="True if we asked and got no usable answer.")
    confirm_with: str | None = Field(default=None, description="persona id best placed to confirm")


class Provenanced(_Strict):
    source: list[Source] = Field(default_factory=list)
    default: Default | None = None

    @model_validator(mode="after")
    def _has_provenance(self) -> Provenanced:
        if not self.source and self.default is None:
            raise ValueError(
                f"{type(self).__name__} {getattr(self, 'id', '') or ''} has neither source nor "
                "default: every decision must cite a conversation or be marked as a default"
            )
        return self

    @property
    def is_default(self) -> bool:
        return self.default is not None and not self.source


# ----------------------------------------------------------------------------- building blocks --
class ProductMeta(_Strict):
    product_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str
    client_name: str
    version: str
    parent_version: str | None = None
    repo_url: str | None = None

    @field_validator("version", "parent_version")
    @classmethod
    def _semver(cls, v: str | None) -> str | None:
        if v is not None and not SEMVER.match(v):
            raise ValueError(f"not a semver X.Y.Z: {v!r}")
        return v


class OrderRef(_Strict):
    order_id: str
    kind: Literal["new_product", "change"]
    sim_run_id: str
    received_at: datetime
    virtual_now: datetime
    request_text: str


class Metric(Provenanced):
    id: str
    metric: str
    target: str


class Persona(_Strict):
    id: str
    name: str
    role: str | None = None
    ask_about: str | None = None


class GlossaryTerm(Provenanced):
    term: str
    meaning: str


class DeliveryKind(Provenanced):
    kind: str = Field(description="e.g. ticket.created, approval.decided, schedule.<name>; '*' wildcard allowed")
    description: str = ""
    payload_schema: dict[str, Any] = Field(default_factory=dict)
    handler: str = Field(description="python 'module:function' inside app/domain or 'kernel:approvals'")
    deadline_s: int = 60


class ErrorPolicy(_Strict):
    retry_on: list[int | Literal["timeout", "connection"]] = Field(
        default_factory=lambda: [429, 502, 503, 504, "timeout", "connection"]
    )
    max_attempts: int = 5
    base_backoff_s: float = 0.25
    max_backoff_s: float = 8.0


class ServiceTool(Provenanced):
    tool: str
    purpose: str = ""
    mutating: bool
    money: bool = False
    idempotency_param: str | None = None
    input_schema: dict[str, Any] = Field(default_factory=dict)
    sample_response: Any = None
    errors: ErrorPolicy = Field(default_factory=ErrorPolicy)

    @model_validator(mode="after")
    def _money_is_mutating_and_keyed(self) -> ServiceTool:
        if self.money and not self.mutating:
            raise ValueError(f"tool {self.tool}: a money tool must be mutating")
        if self.money and not self.idempotency_param:
            raise ValueError(f"tool {self.tool}: a money tool must declare its idempotency_param")
        return self


class Fact(Provenanced):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    from_tool: str
    json_path: str
    type: Literal["int", "cents", "decimal", "bool", "str", "date", "datetime", "list", "object"]
    unit: str | None = None
    meaning: str = ""


class ExtractionField(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    type: Literal["bool", "str", "enum", "list[str]", "int"]
    enum: list[str] | None = None
    description: str
    evidence_required: bool = Field(
        False, description="True → a true/non-null value must carry a verbatim quote from the text."
    )

    @model_validator(mode="after")
    def _enum_values(self) -> ExtractionField:
        if self.type == "enum" and not self.enum:
            raise ValueError(f"extraction field {self.name}: enum type needs enum values")
        return self


class Extraction(_Strict):
    model_tier: Literal["none", "cheap", "mid"] = "cheap"
    fields: list[ExtractionField] = Field(default_factory=list)


class Param(_Strict):
    value: Any
    type: Literal["int", "cents", "decimal", "percent", "bool", "str", "date", "days", "list"]
    unit: str | None = None
    inclusive: bool | None = Field(
        default=None, description="For thresholds/windows: does the boundary value itself qualify?"
    )


class Boundary(_Strict):
    case: str
    expect: str


class Example(_Strict):
    id: str
    given: dict[str, Any]
    expect: dict[str, Any]


class Formal(_Strict):
    """Optional machine-checkable form (small expression DSL, see harness.examiner.formal)."""

    expr: str
    vars: dict[str, str] = Field(default_factory=dict)


RuleKind = Literal[
    "eligibility",
    "amount",
    "approval",
    "routing",
    "reply",
    "schedule",
    "safety",
    "identification",
    "other",
]


class Rule(Provenanced):
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]*$")
    title: str
    text: str
    kind: RuleKind
    params: dict[str, Param] = Field(default_factory=dict)
    formal: Formal | None = None
    boundaries: list[Boundary] = Field(default_factory=list)
    examples: list[Example] = Field(default_factory=list)
    precedence: int = Field(50, description="Lower runs first when rules conflict.")
    status: Literal["active", "superseded"] = "active"


class AppliesBy(_Strict):
    anchor: str = Field(description="Which timestamp selects the rule set, e.g. 'ticket.created_at'")
    fallback: str = "delivery.virtual_now"


class RuleSet(Provenanced):
    id: str
    effective_from: datetime | None = None
    applies_by: AppliesBy = Field(default_factory=lambda: AppliesBy(anchor="delivery.virtual_now"))
    rules: list[Rule]

    @model_validator(mode="after")
    def _unique_rule_ids(self) -> RuleSet:
        ids = [r.id for r in self.rules]
        dup = {i for i in ids if ids.count(i) > 1}
        if dup:
            raise ValueError(f"rule set {self.id}: duplicate rule ids {sorted(dup)}")
        return self


class Approvals(Provenanced):
    limit_cents: int | None = None
    inclusive_at_limit: bool = False
    channel: str | None = None
    request_tool: str | None = None
    decision_kind: str = "approval.decided"
    id_path: str = "$.payload.approval_id"
    decision_path: str = "$.payload.decision"
    dedupe_on: list[str] = Field(default_factory=lambda: ["event_id", "approval_id"])


class Escalation(Provenanced):
    status: str | None = None
    note_required: bool = True
    triggers: list[str] = Field(default_factory=list, description="rule ids")


class Replies(Provenanced):
    style: str = ""
    signature: str | None = None
    cite_rules: bool = True
    language: str = "en"


class Cap(_Strict):
    kind: Literal["remaining_paid", "fact", "none"] = "none"
    source_fact: str | None = None


class Guards(Provenanced):
    test_mode_only: bool = True
    money_tools: list[str] = Field(default_factory=list)
    require_approval_above_cents: int | None = None
    cap: Cap = Field(default_factory=Cap)
    max_money_actions_per_entity: int = 1
    kill_switch: bool = True


class Schedule(Provenanced):
    name: str
    cadence_hint: str | None = None
    action: str
    handler: str | None = None


class DefaultEntry(_Strict):
    """Index of defaults (each also sits inline on the decision it closes)."""

    id: str
    topic: str
    decision: str
    reason: str
    alternatives: list[str] = Field(default_factory=list)
    asked: bool = False
    confirm_with: str | None = None
    applies_to: list[str] = Field(default_factory=list, description="rule/section ids")


class Decision(Provenanced):
    id: str
    decision: str
    reason: str
    alternatives: list[str] = Field(default_factory=list)


class OpenQuestion(_Strict):
    topic: str
    why_unresolved: str


class RuleChange(_Strict):
    id: str
    before: Any = None
    after: Any = None


class ChangelogEntry(_Strict):
    version: str
    order_id: str
    summary: str
    rules_added: list[str] = Field(default_factory=list)
    rules_changed: list[RuleChange] = Field(default_factory=list)
    effective_from: datetime | None = None


# ----------------------------------------------------------------------------- the mold ---------
class Mold(_Strict):
    mold_schema: Literal["vdh.mold/1"] = MOLD_SCHEMA_ID
    product: ProductMeta
    orders: list[OrderRef] = Field(min_length=1)
    success: list[Metric] = Field(default_factory=list)
    personas: list[Persona] = Field(default_factory=list)
    glossary: list[GlossaryTerm] = Field(default_factory=list)
    deliveries: list[DeliveryKind] = Field(default_factory=list)
    services: list[ServiceTool] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    extraction: Extraction = Field(default_factory=Extraction)
    rule_sets: list[RuleSet] = Field(min_length=1)
    approvals: Approvals | None = None
    escalation: Escalation | None = None
    replies: Replies | None = None
    guards: Guards
    schedules: list[Schedule] = Field(default_factory=list)
    defaults: list[DefaultEntry] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    changelog: list[ChangelogEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistency(self) -> Mold:
        errs: list[str] = []
        # rule sets: effective_from strictly increasing; at most one open-start set
        starts = [rs.effective_from for rs in self.rule_sets]
        if sum(1 for s in starts if s is None) > 1:
            errs.append("more than one rule set without effective_from")
        dated = [s for s in starts if s is not None]
        if dated != sorted(dated) or len(set(dated)) != len(dated):
            errs.append("rule_sets must be ordered by strictly increasing effective_from")
        # personas referenced by sources exist
        persona_ids = {p.id for p in self.personas}
        for src in self._all_sources():
            if src.persona is not None and persona_ids and src.persona not in persona_ids:
                errs.append(f"source cites unknown persona {src.persona!r}")
        # money tools are declared services and flagged money
        tools = {s.tool: s for s in self.services}
        for t in self.guards.money_tools:
            if t not in tools:
                errs.append(f"guards.money_tools names undeclared service {t!r}")
            elif not tools[t].money:
                errs.append(f"guards.money_tools names {t!r} but its service entry is not money=true")
        # defaults index ids are unique (index <-> inline cross-check lives in harness.mold.validate)
        ids = [d.id for d in self.defaults]
        if len(ids) != len(set(ids)):
            errs.append("duplicate ids in defaults[]")
        # escalation triggers reference real rules
        rule_ids = {r.id for rs in self.rule_sets for r in rs.rules}
        if self.escalation:
            for t in self.escalation.triggers:
                if t not in rule_ids:
                    errs.append(f"escalation trigger {t!r} is not a rule id")
        if self.product.parent_version is None and any(o.kind == "change" for o in self.orders):
            errs.append("a mold produced by a change order must name parent_version")
        if errs:
            raise ValueError("; ".join(errs))
        return self

    # helpers ---------------------------------------------------------------------------------
    def _provenanced(self) -> list[Provenanced]:
        items: list[Provenanced] = [
            *self.success,
            *self.glossary,
            *self.deliveries,
            *self.services,
            *self.facts,
            *self.rule_sets,
            *(r for rs in self.rule_sets for r in rs.rules),
            *self.schedules,
            *self.decisions,
            self.guards,
        ]
        items += [x for x in (self.approvals, self.escalation, self.replies) if x is not None]
        return items

    def _all_sources(self) -> list[Source]:
        return [s for item in self._provenanced() for s in item.source]

    def active_rule_ids(self) -> list[str]:
        return [r.id for rs in self.rule_sets for r in rs.rules if r.status == "active"]

    def inline_defaults(self) -> list[tuple[str, Default]]:
        out = []
        for item in self._provenanced():
            if item.default is not None:
                label = (
                    getattr(item, "id", None)
                    or getattr(item, "tool", None)
                    or getattr(item, "name", None)
                    or getattr(item, "kind", None)
                    or type(item).__name__
                )
                out.append((str(label), item.default))
        return out
