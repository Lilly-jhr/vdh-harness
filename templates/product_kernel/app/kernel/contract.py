"""Kernel ⇄ domain contract (PLAN.md D4). Vendored unchanged into every product repo.

The builder agent writes ``app/domain/``. The kernel owns everything else. This file is the whole
interface between them, and it is the only code the examiner is told about (besides the mold), so
holdout checks never depend on builder internals.

Design rules encoded here:
* Money is **integer cents**.
* Domain code never mutates the world directly. It returns a ``Decision`` whose ``actions`` the
  kernel executor runs behind its guards (approval, cap, idempotency).
* ``effect_scope`` comes from business ids (order/line/…), never from request ids or versions. That
  makes side effects exactly-once across retries, duplicates, re-sends and a blue-green switch.
* Extraction output is data. The model never chooses tools or amounts.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

KERNEL_CONTRACT_VERSION = "1"


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Delivery(_M):
    request_id: str
    product_id: str
    kind: str
    virtual_now: datetime
    payload: dict[str, Any] = Field(default_factory=dict)


class Action(_M):
    tool: str = Field(description="a mutating world tool declared in the mold")
    args: dict[str, Any] = Field(description="tool args WITHOUT the idempotency key (kernel adds it)")
    purpose: str = Field(description="stable verb for the effect, e.g. 'refund', 'reply', 'set_status'")
    effect_scope: str = Field(description="business identity of the effect, e.g. 'order:O-1/line:L-2' or 'ticket:T-9'")
    money_cents: int | None = Field(None, ge=0, description="amount moved by this action, if money")
    requires_approval: bool = False
    rule_refs: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _approval_needs_money(self) -> Action:
        if self.requires_approval and self.money_cents is None:
            raise ValueError("requires_approval is only meaningful on a money action")
        return self


class Reply(_M):
    text: str
    rule_refs: list[str] = Field(default_factory=list)
    internal: bool = Field(False, description="True → internal note, not customer-visible")


Outcome = Literal["handled", "deferred", "rejected"]


class Decision(_M):
    entity_key: str = Field(description="what this decision is about, e.g. 'ticket:T-9'")
    actions: list[Action] = Field(default_factory=list)
    replies: list[Reply] = Field(default_factory=list)
    status_after: str | None = Field(None, description="target entity status, e.g. 'solved'")
    handoff: bool = Field(False, description="hand to a person (no money actions allowed)")
    rule_refs: list[str] = Field(default_factory=list)
    outcome: Outcome = "handled"
    summary: str

    @model_validator(mode="after")
    def _handoff_moves_no_money(self) -> Decision:
        if self.handoff and any(a.money_cents for a in self.actions):
            raise ValueError("a hand-off decision must not move money")
        return self


class DeliveryResult(_M):
    request_id: str
    status: Outcome
    summary: str
    version: str
    decision: Decision | None = None
