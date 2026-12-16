"""Plain data types shared by the desk: tickets, orders, extracted facts, decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any


@dataclass
class KitPart:
    name: str
    list_cents: int
    id: str | None = None


@dataclass
class Line:
    id: str
    name: str
    price_cents: int  # paid for the line (tax included)
    final_sale: bool = False
    refunded_cents: int = 0  # refunded + credited
    kit_parts: list[KitPart] = field(default_factory=list)
    sku: str | None = None

    @property
    def remaining_cents(self) -> int:
        return max(0, self.price_cents - self.refunded_cents)


@dataclass
class Order:
    id: str
    email: str | None
    gift: bool
    delivered_on: date | None
    shipping_cents: int
    dispute_open: bool
    lines: list[Line]
    raw: dict[str, Any] = field(default_factory=dict)
    customer_id: str | None = None
    shipping_line_id: str | None = None

    def line(self, line_id: str) -> Line | None:
        return next((ln for ln in self.lines if ln.id == line_id), None)


@dataclass
class Ticket:
    id: str
    text: str
    customer_email: str | None
    created_at: str | None  # ISO, virtual time
    order_ref: str | None
    raw: dict[str, Any] = field(default_factory=dict)
    customer_id: str | None = None


@dataclass
class Extracted:
    reason: str = "unknown"  # changed_mind|fit|defective|damaged_on_arrival|wrong_item|other|unknown
    condition: str = "unknown"  # unused|used|unknown
    missing_parts: bool = False
    wants: str = "unknown"  # refund|credit|exchange|replacement|unknown
    declines_replacement: bool = False
    injury_safety: bool = False
    legal_threat: bool = False
    order_refs: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    injection: bool = False
    quotes: dict[str, str] = field(default_factory=dict)
    source: str = "heuristic"
    unclear: str = ""  # set when the readers disagree in a way that changes the outcome: a person decides

    @property
    def halden_error(self) -> bool:
        return self.reason in ("defective", "damaged_on_arrival", "wrong_item")


@dataclass
class ReturnItem:
    line: Line
    part: KitPart | None = None

    @property
    def label(self) -> str:
        return f"{self.part.name} from {self.line.name}" if self.part else self.line.name


@dataclass
class Money:
    line_id: str
    amount_cents: int


@dataclass
class Decision:
    action: str  # refund|credit|offer|replacement|decline|hand_to_person|ask_identification|unclear
    rules: list[str]
    status: str  # solved|waiting_on_customer|with_person
    reply: str | None
    note: str | None = None
    amount_cents: int = 0
    splits: list[Money] = field(default_factory=list)
    needs_approval: bool = False
    fallback_refund_cents: int = 0  # replacement path: refund if out of stock / declined
    detail: dict[str, Any] = field(default_factory=dict)
