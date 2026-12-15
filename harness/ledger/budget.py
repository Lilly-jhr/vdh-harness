"""Budget envelopes + kill switch (PLAN.md D5 BudgetGuard).

The total budget (``SIMHOURS_BUDGET_USD``, or an order's ``model_gateway`` budget) is split into
envelopes. Runtime spend is ring-fenced, so build stages can never starve live deliveries:

    build 55% · change 15% · runtime 25% · reserve 5%

* ``check(envelope, estimate)`` → ``ALLOW`` | ``DEGRADE`` (switch to the profile's cheap model) |
  ``DENY``.
* At 95% of the total, or when ``$WORKDIR/KILL`` exists, every build/change call is denied
  (kill switch). Runtime keeps its own envelope, and the app then falls back to heuristics-only,
  which means hand to a person.
* With no total budget configured (local runs on a subscription or free tiers), every call is
  allowed, but spend is still recorded.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Literal

from harness.jsonutil import money

Envelope = Literal["build", "change", "runtime", "reserve"]

DEFAULT_SPLIT: dict[str, Decimal] = {
    "build": Decimal("0.55"),
    "change": Decimal("0.15"),
    "runtime": Decimal("0.25"),
    "reserve": Decimal("0.05"),
}
KILL_AT = Decimal("0.95")
DEGRADE_AT = Decimal("0.80")  # share of an envelope after which callers should use the cheap tier


class Verdict(StrEnum):
    ALLOW = "allow"
    DEGRADE = "degrade"
    DENY = "deny"


@dataclass
class BudgetGuard:
    total_usd: Decimal | None
    kill_file: Path | None = None
    split: dict[str, Decimal] = field(default_factory=lambda: dict(DEFAULT_SPLIT))
    spent: dict[str, Decimal] = field(default_factory=lambda: {k: Decimal(0) for k in DEFAULT_SPLIT})
    _killed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if abs(sum(self.split.values()) - Decimal(1)) > Decimal("0.0001"):
            raise ValueError("budget split must sum to 1")

    # ------------------------------------------------------------------ queries -------------------
    def limit(self, envelope: Envelope) -> Decimal | None:
        if self.total_usd is None:
            return None
        return money(self.total_usd * self.split[envelope])

    @property
    def total_spent(self) -> Decimal:
        return money(sum(self.spent.values(), Decimal(0)))

    @property
    def killed(self) -> bool:
        if self._killed:
            return True
        if self.kill_file is not None and self.kill_file.exists():
            return True
        return bool(self.total_usd is not None and self.total_spent >= self.total_usd * KILL_AT)

    def check(self, envelope: Envelope, estimate_usd: Decimal | float | int = 0) -> Verdict:
        est = money(estimate_usd)
        with self._lock:
            if envelope != "runtime" and self.killed:
                return Verdict.DENY
            lim = self.limit(envelope)
            if lim is None:
                return Verdict.ALLOW
            after = self.spent[envelope] + est
            if envelope == "runtime" and after > lim:
                # runtime may borrow the reserve before it is denied
                reserve_left = self.limit("reserve") - self.spent["reserve"]  # type: ignore[operator]
                if after - lim <= reserve_left:
                    return Verdict.DEGRADE
                return Verdict.DENY
            if after > lim:
                return Verdict.DENY
            if after > lim * DEGRADE_AT:
                return Verdict.DEGRADE
            return Verdict.ALLOW

    # ------------------------------------------------------------------ updates -------------------
    def record(self, envelope: Envelope, cost_usd: Decimal | None) -> None:
        """Record actual spend. ``None`` (unknown cost) is recorded as 0 here; the gap is disclosed
        via the ledger's ``cost_basis='unknown'`` rows, never estimated."""
        if cost_usd is None:
            return
        with self._lock:
            lim = self.limit(envelope)
            c = money(cost_usd)
            if envelope == "runtime" and lim is not None and self.spent["runtime"] + c > lim:
                overflow = self.spent["runtime"] + c - lim
                self.spent["runtime"] = lim
                self.spent["reserve"] = money(self.spent["reserve"] + overflow)
            else:
                self.spent[envelope] = money(self.spent[envelope] + c)

    def kill(self) -> None:
        self._killed = True

    def unkill(self) -> None:
        self._killed = False
        if self.kill_file is not None and self.kill_file.exists():
            self.kill_file.unlink()

    def snapshot(self) -> dict[str, object]:
        return {
            "total_usd": None if self.total_usd is None else str(self.total_usd),
            "killed": self.killed,
            "envelopes": {
                k: {
                    "limit_usd": None if self.limit(k) is None else str(self.limit(k)),  # type: ignore[arg-type]
                    "spent_usd": str(v),
                }
                for k, v in self.spent.items()
            },
        }
