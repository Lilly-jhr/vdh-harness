"""Price table lookup and cost computation (PLAN.md D5 ``cost_basis``).

``cost_for`` never guesses. If any token class that occurred has no price, the result is
``(None, "unknown")``, so the gap shows up in the ledger and in CLAIMS.md instead of becoming a
made-up figure.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml

from harness.jsonutil import money, sha256_hex

PRICES_FILE = Path(__file__).resolve().parents[2] / "config" / "prices.yaml"
MTOK = Decimal(1_000_000)


@dataclass(frozen=True)
class PriceRow:
    provider: str
    model: str
    input: Decimal | None
    output: Decimal | None
    cache_read: Decimal | None
    cache_write: Decimal | None
    source: str


@dataclass(frozen=True)
class PriceTable:
    rows: dict[tuple[str, str], PriceRow]
    sha: str  # first 12 hex of the file's sha256 → price_ref "prices.yaml@<sha>#provider/model"

    def ref(self, row: PriceRow) -> str:
        return f"prices.yaml@{self.sha}#{row.provider}/{row.model}"


def _dec(v: object) -> Decimal | None:
    return None if v is None else Decimal(str(v))


@lru_cache(maxsize=4)
def load_prices(path: Path = PRICES_FILE) -> PriceTable:
    raw = path.read_bytes()
    doc = yaml.safe_load(raw) or {}
    rows = {}
    for r in doc.get("rows", []):
        if not r.get("source"):
            raise ValueError(f"price row {r.get('provider')}/{r.get('model')} has no source")
        row = PriceRow(
            provider=r["provider"],
            model=r["model"],
            input=_dec(r.get("input")),
            output=_dec(r.get("output")),
            cache_read=_dec(r.get("cache_read")),
            cache_write=_dec(r.get("cache_write")),
            source=r["source"],
        )
        rows[(row.provider, row.model)] = row
    return PriceTable(rows=rows, sha=sha256_hex(raw)[:12])


def cost_for(
    table: PriceTable,
    provider: str,
    model: str,
    *,
    tokens_in: int | None,
    tokens_out: int | None,
    cache_read: int | None = 0,
    cache_write: int | None = 0,
) -> tuple[Decimal | None, str | None]:
    """Return ``(cost_usd, price_ref)``. ``(None, None)`` means unknown (no row, or a used token
    class has no price, or token counts are missing)."""
    row = table.rows.get((provider, model))
    if row is None or tokens_in is None or tokens_out is None:
        return None, None
    parts: list[tuple[int, Decimal | None]] = [
        (tokens_in, row.input),
        (tokens_out, row.output),
        (cache_read or 0, row.cache_read),
        (cache_write or 0, row.cache_write),
    ]
    total = Decimal(0)
    for n, price in parts:
        if n == 0:
            continue
        if price is None:
            return None, None
        total += Decimal(n) * price / MTOK
    return money(total), table.ref(row)
