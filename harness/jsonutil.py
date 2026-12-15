"""Canonical JSON + small time/id helpers shared by the ledger, exports and verifiers."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from ulid import ULID

MONEY_QUANT = Decimal("0.000001")  # ledger cost precision: 6 dp USD


def money(v: Decimal | int | str | float) -> Decimal:
    """Normalise a USD amount to 6 dp. Floats are converted through ``str`` to avoid binary noise."""
    d = Decimal(str(v)) if isinstance(v, float) else Decimal(v)
    return d.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def _default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return format(o, "f")
    if isinstance(o, datetime):
        return iso(o)
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")
    if isinstance(o, set | frozenset):
        return sorted(o)
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def canonical(obj: Any) -> str:
    """Deterministic JSON: sorted keys, no whitespace, UTF-8, Decimal as plain string."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default)


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime; all harness timestamps are UTC-aware")
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    """Sortable unique id, e.g. ``sr_01JF...``."""
    return f"{prefix}_{ULID()}"
