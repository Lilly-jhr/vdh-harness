"""Append the routing changes made by hand to ``ledger/routing_changes.jsonl``, with figures from the ledger.

``vdh routing set`` (which would record a change when it is made) was never built, so the two changes made
for the Friday runs are recorded here afterwards. Every figure below is computed from ledger rows and names
the stage runs (or runtime calls) it comes from. Re-running appends nothing: rows are keyed on change_id.

    uv run python scripts/record_routing_changes.py            # print what would be appended
    uv run python scripts/record_routing_changes.py --write
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from harness.ledger.models import Metric, ModelCall, RoutingChange, StageRun
from harness.ledger.writer import Ledger

ROOT = Path(__file__).resolve().parents[1]


def _d(x: float) -> Decimal:
    return Decimal(str(round(x, 6)))


def opus_change(stages: list[dict]) -> RoutingChange:
    impl = [s for s in stages if s["stage"] == "implement" and s.get("attempt") == 1 and s.get("cost_usd")]
    son = [s for s in impl if s["model"] == "sonnet"]
    opu = [s for s in impl if s["model"] == "opus"]

    def metrics(rows: list[dict], tag: str) -> list[Metric]:
        ids = [s["stage_run_id"] for s in rows]
        return [
            Metric(name=f"{tag} implement attempt-1 runs", value=len(rows), unit="runs", stage_run_ids=ids),
            Metric(
                name=f"{tag} mean notional cost, implement attempt 1",
                value=_d(statistics.mean(float(s["cost_usd"]) for s in rows)),
                unit="USD (subscription_notional)",
                stage_run_ids=ids,
            ),
            Metric(
                name=f"{tag} median duration, implement attempt 1",
                value=int(statistics.median(s["duration_ms"] for s in rows) / 1000),
                unit="s",
                stage_run_ids=ids,
            ),
        ]

    before, after = metrics(son, "sonnet"), metrics(opu, "opus")
    return RoutingChange(
        change_id="rc-2026-12-18-implement-opus",
        at=datetime.fromisoformat("2026-12-18T15:00:52+00:00"),  # commit d2eea4a (config/routing.yaml)
        from_version=1,
        to_version=2,
        route="implement, implement.change",
        before={"harness": "claude_code", "provider": "claude_code_cli", "model": "sonnet"},
        after={"harness": "claude_code", "provider": "claude_code_cli", "model": "opus"},
        reason=(
            "Halden rehearsals r1-r3 on sonnet left rule logic wrong with a correct mold (fee before cap, kit "
            "part refunds); opus is the stronger coder, and its notional cost stays far under VDH_MAX_ORDER_USD."
        ),
        trigger="manual",
        evidence_before=before,
        evidence_after=after,
        measured_effect=(
            f"Notional cost of the first builder attempt went from ${before[1].value} (mean of {len(son)} sonnet "
            f"runs) to ${after[1].value} (mean of {len(opu)} opus runs), median time {before[2].value}s -> "
            f"{after[2].value}s. The runs are on different products (Halden rehearsals vs contract checks and "
            "Larkspur), so the effect on correctness is not measured like for like."
        ),
    )


def reader_change(calls: list[dict]) -> RoutingChange:
    rt = [c for c in calls if c["scope"] == "runtime"]
    ds = [c for c in rt if c["provider"] == "dashscope"]
    orr = [c for c in rt if c["provider"] == "openrouter"]
    if not orr:
        raise SystemExit("no OpenRouter runtime calls in the ledger yet: run `vdh ledger import-runtime` first")

    def metrics(rows: list[dict], tag: str) -> list[Metric]:
        ok = [c for c in rows if c["ok"]]
        costs = [float(c["cost_usd"]) for c in ok if c.get("cost_usd") is not None]
        note = f"call_ids: {rows[0]['call_id']} .. {rows[-1]['call_id']} ({len(rows)} rows, scope runtime)"
        return [
            Metric(name=f"{tag} reader calls", value=len(rows), unit="calls", note=note),
            Metric(name=f"{tag} ok rate", value=_d(len(ok) / len(rows)), unit="fraction", note=note),
            Metric(
                name=f"{tag} mean cost per ok call",
                value=_d(statistics.mean(costs)) if costs else 0,
                unit=f"USD ({'/'.join(sorted({c['cost_basis'] for c in ok}))})",
                note=note,
            ),
            Metric(
                name=f"{tag} median latency",
                value=int(statistics.median(c["latency_ms"] for c in rows)),
                unit="ms",
                note=note,
            ),
        ]

    before, after = metrics(ds, "DashScope qwen3.8-flash"), metrics(orr, "OpenRouter gpt-4o-mini")
    return RoutingChange(
        change_id="rc-2026-12-19-reader-openrouter",
        at=datetime.fromisoformat("2026-12-19T15:54:31+00:00"),  # harness restart with VDH_READER_PROVIDER=openrouter
        from_version=2,
        to_version=3,
        route="runtime.extract (live app reader)",
        before={"provider": "dashscope", "model": "qwen3.8-flash", "cost_basis": "price_table"},
        after={"provider": "openrouter", "model": "openai/gpt-4o-mini", "cost_basis": "gateway_reported"},
        reason=(
            "DashScope returns tokens but no price, so the live app's cost per delivery could only be estimated "
            "from a price table; OpenRouter reports the billed cost of each call, so it is measured."
        ),
        trigger="manual",
        evidence_before=before,
        evidence_after=after,
        measured_effect=(
            f"Cost per ok reader call ${before[2].value} ({before[2].unit}) -> ${after[2].value} ({after[2].unit}); "
            f"median latency {before[3].value} ms -> {after[3].value} ms; ok rate {before[1].value} -> "
            f"{after[1].value}. Different Sim Hours runs, same client and ticket mix."
        ),
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--only", choices=["opus", "reader"], default=None)
    a = ap.parse_args()
    led = Ledger(ROOT / "ledger")
    have = {r["change_id"] for r in led.read(RoutingChange)}
    rows = []
    if a.only in (None, "opus"):
        rows.append(opus_change(led.read(StageRun)))
    if a.only in (None, "reader"):
        rows.append(reader_change(led.read(ModelCall)))
    for r in rows:
        if r.change_id in have:
            print(f"skip {r.change_id}: already in the ledger")
            continue
        print(json.dumps(r.model_dump(mode="json"), indent=1)[:3000])
        if a.write:
            led.append(r)
            print(f"appended {r.change_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
