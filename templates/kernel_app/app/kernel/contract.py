"""The kernel ⇄ domain contract. The builder writes ``app/domain/``; everything here is fixed.

A delivery reaches the domain as a :class:`Delivery`. The domain answers with a :class:`Plan` (what to
do, as world tool calls) or an :class:`Outcome` (nothing to do). The kernel runs the plan: each step
exactly once, with an idempotency key built from the step's business ``scope`` (never the request id
or the version), pausing for a person's approval when the plan has one, retrying after outages and
returning the same answer when the same request, event or entity comes again.

Plans are stored as JSON, so every field must be JSON-serialisable (no callables, no datetimes).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal

Status = Literal["handled", "deferred", "rejected"]


@dataclass
class Delivery:
    request_id: str
    kind: str
    virtual_now: str  # ISO 8601 with offset; the scenario clock. Never use the machine clock.
    payload: dict[str, Any]
    product_id: str = ""

    @property
    def now(self) -> datetime:
        from app.kernel.util import parse_dt

        dt = parse_dt(self.virtual_now)
        if dt is None:
            raise ValueError(f"delivery {self.request_id}: unreadable virtual_now {self.virtual_now!r}")
        return dt


@dataclass
class Step:
    """One world tool call.

    ``id`` must be unique within its plan (e.g. ``"refund-L1"``). ``scope`` is the business key the
    idempotency key is built from (e.g. ``"order:HO-1/line:L1"``); two plans that must never both
    pay set the same scope and id. Leave ``scope`` empty to use the plan's entity.
    Do not put an idempotency key in ``args``: the kernel adds it under the tool's own parameter name.
    ``money_cents`` marks a step that moves money (refund, credit, payout, …): the kernel refuses it
    if the amount is not a positive integer, and runs ``domain.guard`` (if defined) just before it.
    ``optional`` steps (notes, posts) may fail without stopping the plan.
    """

    id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    scope: str = ""
    money_cents: int | None = None
    optional: bool = False


@dataclass
class Approval:
    """Ask a person before the plan's ``post`` steps run (e.g. a payment above a limit).

    ``request`` is the tool call that asks (e.g. a team-chat approval request); the kernel reads the
    returned approval id from ``id_field`` in the tool's response. The decision arrives later as an
    approval delivery; the kernel matches it by that id, dedupes repeats, and then runs ``post`` (approved)
    or the plan's ``on_rejected`` steps (rejected). The stored plan is executed as decided; it is
    never re-decided.
    """

    request: Step
    id_field: str = "approval_id"
    amount_cents: int | None = None


@dataclass
class Plan:
    entity: str  # what this decision is about, e.g. "ticket:TK-1"; one decision per entity
    summary: str  # one line for the delivery answer and the logs; name the rules it rests on
    rules: list[str] = field(default_factory=list)  # mold rule ids, e.g. ["R1", "R5"]
    rule_set: str = ""  # the params rule set used (ctx.rule_set_id)
    pre: list[Step] = field(default_factory=list)  # run now
    approval: Approval | None = None
    post: list[Step] = field(default_factory=list)  # run after approval (or now if no approval)
    on_rejected: list[Step] = field(default_factory=list)
    rejected_summary: str = ""
    final_status: str = ""  # optional label for the summary, e.g. "solved"
    data: dict[str, Any] = field(default_factory=dict)  # free JSON for the domain (amounts, ids)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_json(d: dict[str, Any]) -> Plan:
        def st(x: dict) -> Step:
            return Step(**x)

        appr = d.get("approval")
        return Plan(
            entity=d["entity"],
            summary=d["summary"],
            rules=list(d.get("rules") or []),
            rule_set=d.get("rule_set", ""),
            pre=[st(s) for s in d.get("pre") or []],
            approval=Approval(
                request=st(appr["request"]),
                id_field=appr.get("id_field", "approval_id"),
                amount_cents=appr.get("amount_cents"),
            )
            if appr
            else None,
            post=[st(s) for s in d.get("post") or []],
            on_rejected=[st(s) for s in d.get("on_rejected") or []],
            rejected_summary=d.get("rejected_summary", ""),
            final_status=d.get("final_status", ""),
            data=dict(d.get("data") or {}),
        )


@dataclass
class Outcome:
    """A delivery that needs no world action (or was fully handled by reads)."""

    status: Status = "handled"
    summary: str = ""
