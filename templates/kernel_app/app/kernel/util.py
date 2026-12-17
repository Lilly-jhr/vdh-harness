"""Deterministic helpers for domain code: dates on the scenario clock, money in integer cents, keys.

Rules the gate enforces on ``app/domain``: no machine clock (``datetime.now``, ``time.time``,
``date.today``), money as integer cents, ratios with ``Decimal`` and ``ROUND_HALF_UP`` at the end.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo


# ---------------------------------------------------------------- dates -----------------------
def parse_dt(value: Any) -> datetime | None:
    """ISO 8601 → aware datetime (a naive value is taken as UTC). None if unreadable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
        except ValueError:
            return None
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def local_day(value: Any, tz: str | None = None) -> date | None:
    """The business's calendar date for a timestamp. ``tz`` is an IANA name (e.g. "America/New_York");
    without one, the timestamp's own offset is used. A bare date is returned as is."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and len(value.strip()) == 10:
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    dt = parse_dt(value)
    if dt is None:
        return None
    return dt.astimezone(ZoneInfo(tz)).date() if tz else dt.date()


def days_between(start: Any, end: Any, tz: str | None = None) -> int | None:
    """Whole calendar days from ``start`` to ``end`` (the start day is day 0)."""
    a, b = local_day(start, tz), local_day(end, tz)
    return None if a is None or b is None else (b - a).days


def add_days(d: date, n: int) -> date:
    return d + timedelta(days=n)


# ---------------------------------------------------------------- money -----------------------
def to_cents(v: Any, units: str = "minor") -> int | None:
    """A money value → integer cents. ``units`` says what a bare integer means: "minor" (cents) or
    "major" (dollars). Strings like "$12.50" and floats with decimals are always major units."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, dict):
        for k in ("cents", "amount_cents", "minor", "amount", "value"):
            if k in v:
                return to_cents(v[k], "minor" if "cent" in k or k == "minor" else units)
        return None
    if isinstance(v, int):
        return v * 100 if units == "major" else v
    if isinstance(v, float):
        if units == "minor" and v.is_integer():
            return int(v)
        return int((Decimal(str(v)) * 100).quantize(Decimal(1), ROUND_HALF_UP))
    s = str(v).strip().replace("$", "").replace(",", "").replace("USD", "").strip()
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if "." in s or units == "major":
        return int((d * 100).quantize(Decimal(1), ROUND_HALF_UP))
    return int(d)


def dollars(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    c = abs(int(cents))
    return f"{sign}${c // 100:,}.{c % 100:02d}"


def pct_of(cents: int, pct: Any) -> int:
    """``pct`` percent of ``cents``, rounded half up to a whole cent."""
    return int((Decimal(cents) * Decimal(str(pct)) / Decimal(100)).quantize(Decimal(1), ROUND_HALF_UP))


def ratio_of(cents: int, num: Any, den: Any) -> int:
    """cents × num ÷ den, rounded half up to a whole cent (den must be > 0)."""
    return int((Decimal(cents) * Decimal(str(num)) / Decimal(str(den))).quantize(Decimal(1), ROUND_HALF_UP))


# ---------------------------------------------------------------- text and keys ---------------
def norm_text(t: str | None) -> str:
    return " ".join((t or "").lower().split())


def text_hash(*parts: Any) -> str:
    return hashlib.sha256("|".join(norm_text(str(p)) for p in parts).encode()).hexdigest()


def effect_key(product_id: str, scope: str, step_id: str) -> str:
    """Idempotency key: business scope + step, never the request id, amount or version."""
    return "vdh-" + hashlib.sha256(f"{product_id}|{scope}|{step_id}".encode()).hexdigest()[:32]


def first(d: Any, *keys: str, default: Any = None) -> Any:
    """The first present, non-null value among ``keys`` in a dict."""
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return default


def select_rule_set(params: dict[str, Any], anchor: Any) -> dict[str, Any]:
    """Latest rule set whose ``effective_from`` ≤ anchor (null = from the start)."""
    sets = params.get("rule_sets") or [{"id": "rules-v1", "effective_from": None, "params": {}}]
    at = parse_dt(anchor)
    chosen = sets[0]
    for rs in sets:
        eff = parse_dt(rs.get("effective_from"))
        if eff is None or (at is not None and at >= eff):
            chosen = rs
    return chosen
