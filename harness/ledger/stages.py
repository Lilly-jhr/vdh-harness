"""One ledger row per stage run, with its model calls (PLAN.md D5).

Usage::

    async with stage_run("implement", harness_run_id=hr, order_id=oid, sim_run_id=run,
                         product_id=pid, product_version="1.0.0", route=route) as sr:
        res = await run_claude_code(...)
        sr.record(to_call_result(res))            # → one model_calls.jsonl row, appended now
        sr.commit_sha = repo.commit(..., stage_run_id=sr.stage_run_id)
        sr.issue_ref, sr.artifacts = "#3", [transcript_path]

On exit one ``stage_runs.jsonl`` row is written. Its token and cost totals are the exact sums of the
model calls recorded through ``sr`` (reconciliation invariant 1). An exception gives outcome
``fail`` (``killed`` for cancellation or a timeout) and is re-raised; ``sr.outcome`` may be set to
``rejected``/``skipped`` explicitly.

Model-call rows are appended as they happen, so money spent is on disk even if the stage later
crashes. A call whose stage row never got written (hard kill) is reported by ``verify_ledger`` as an
orphan warning.

Stage cost basis: no calls → ``none``; all calls one basis → that basis; free-tier calls mixed with
one paid basis → the paid basis; several paid bases → ``mixed`` (see the calls); any unknown →
``unknown`` with ``cost_usd = null``.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.jsonutil import money, new_id, utcnow
from harness.ledger.models import CostBasis, ModelCall, StageRun
from harness.ledger.writer import Ledger, verify_dir
from harness.routing.prices import PriceTable, load_prices

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN_FIELDS = ("tokens_in", "tokens_out", "tokens_cache_read", "tokens_cache_write")
PAID_BASES = ("gateway_reported", "price_table", "subscription_notional")


def default_ledger_root() -> Path:
    return Path(os.environ.get("VDH_LEDGER_DIR") or REPO_ROOT / "ledger")


def aggregate(calls: list[ModelCall]) -> dict[str, Any]:
    """Stage totals from its model calls: tokens, cost, cost_basis, price_ref."""
    out: dict[str, Any] = {"model_calls": len(calls)}
    for f in TOKEN_FIELDS:
        vals = [getattr(c, f) for c in calls]
        out[f] = None if any(v is None for v in vals) else sum(vals)
    if not calls:
        out.update(
            cost_usd=Decimal(0),
            cost_basis="none",
            price_ref=None,
            tokens_in=0,
            tokens_out=0,
            tokens_cache_read=0,
            tokens_cache_write=0,
        )
        return out
    bases = {c.cost_basis for c in calls}
    if "unknown" in bases:
        out.update(cost_usd=None, cost_basis="unknown", price_ref=None)
        return out
    cost = money(sum((c.cost_usd or Decimal(0) for c in calls), Decimal(0)))
    paid = bases & set(PAID_BASES)
    basis: CostBasis
    if not paid:
        basis = "free_tier" if "free_tier" in bases else "none"
    elif len(paid) == 1:
        basis = next(iter(paid))  # type: ignore[assignment]
    else:
        basis = "mixed"
    refs = sorted({c.price_ref for c in calls if c.price_ref})
    out.update(cost_usd=cost, cost_basis=basis, price_ref=",".join(refs) or None)
    return out


@dataclass
class StageRunCtx:
    stage_run_id: str
    harness_run_id: str
    stage: str
    ledger: Ledger
    meta: dict[str, Any]
    prices: PriceTable | None = None
    calls: list[ModelCall] = field(default_factory=list)
    outcome: str | None = None  # None → "ok" on clean exit
    commit_sha: str | None = None
    issue_ref: str | None = None
    artifacts: list[str] = field(default_factory=list)
    note: str = ""
    row: dict[str, Any] | None = None  # the written stage row (after exit)

    def record(self, call: Any) -> ModelCall:
        """Record one model call (a ``ModelCall``, or a ``providers.CallResult``) for this stage now."""
        from harness.routing.providers import CallResult, to_model_call

        if isinstance(call, CallResult):
            mc = to_model_call(
                call,
                self.prices or load_prices(),
                scope="build",
                harness=self.meta.get("harness") or "none",
                stage_run_id=self.stage_run_id,
                product_id=self.meta.get("product_id"),
                product_version=self.meta.get("product_version"),
            )
        elif isinstance(call, ModelCall):
            if call.stage_run_id != self.stage_run_id:
                call = call.model_copy(update={"stage_run_id": self.stage_run_id})
            mc = call
        else:
            raise TypeError(f"record(): expected ModelCall or CallResult, got {type(call).__name__}")
        ModelCall.model_validate(mc.model_dump())  # re-run validators after a model_copy
        self.ledger.append(mc)
        self.calls.append(mc)
        return mc

    @property
    def cost_so_far(self) -> Decimal:
        return money(sum((c.cost_usd or Decimal(0) for c in self.calls), Decimal(0)))


@asynccontextmanager
async def stage_run(
    stage: str,
    *,
    harness_run_id: str,
    order_id: str | None = None,
    sim_run_id: str | None = None,
    order_kind: str | None = None,
    product_id: str | None = None,
    product_version: str | None = None,
    attempt: int = 1,
    route: Any = None,  # harness.routing.config.Route
    routing_version: int | None = None,
    harness: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    ledger: Ledger | Path | None = None,
    prices: PriceTable | None = None,
    stage_run_id: str | None = None,
) -> AsyncIterator[StageRunCtx]:
    led = ledger if isinstance(ledger, Ledger) else Ledger(Path(ledger) if ledger else default_ledger_root())
    if route is not None:
        harness = harness or route.harness
        provider = provider or route.provider
        model = model or route.model or None
    meta = dict(
        sim_run_id=sim_run_id,
        order_id=order_id,
        order_kind=order_kind,
        product_id=product_id,
        product_version=product_version,
        attempt=attempt,
        routing_version=routing_version,
        harness=harness or "none",
        provider=provider,
        model=model,
    )
    ctx = StageRunCtx(
        stage_run_id=stage_run_id or new_id("sr"),
        harness_run_id=harness_run_id,
        stage=stage,
        ledger=led,
        meta=meta,
        prices=prices,
    )
    started, t0 = utcnow(), time.monotonic()
    error: BaseException | None = None
    try:
        yield ctx
    except BaseException as e:
        error = e
        raise
    finally:
        if error is not None and ctx.outcome in (None, "ok"):
            killed = isinstance(error, asyncio.CancelledError | TimeoutError | KeyboardInterrupt)
            ctx.outcome = "killed" if killed else "fail"
            msg = f"{type(error).__name__}: {error}"[:400]
            ctx.note = f"{ctx.note}; {msg}" if ctx.note else msg
        ended = utcnow()
        if ended < started:
            ended = started
        row = StageRun(
            stage_run_id=ctx.stage_run_id,
            harness_run_id=harness_run_id,
            stage=stage,  # type: ignore[arg-type]
            started_at=started,
            ended_at=ended,
            duration_ms=int((time.monotonic() - t0) * 1000),
            outcome=ctx.outcome or "ok",  # type: ignore[arg-type]
            commit_sha=ctx.commit_sha,
            issue_ref=ctx.issue_ref,
            artifacts=[str(a) for a in ctx.artifacts],
            note=ctx.note,
            **meta,
            **aggregate(ctx.calls),
        )
        ctx.row = led.append(row)


# ------------------------------------------------------------------------------- verify -----------
@dataclass
class LedgerCheck:
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _dec(v: Any) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def verify_ledger(root: Path | None = None) -> LedgerCheck:
    """Invariants checkable from the ledger alone: every hash chain intact (D5 #7) and every stage row
    equal to the exact sums of its model calls (D5 #1). Plus: stage_run_ids unique, routing changes have
    a reason and cite stage runs that exist (D5 #6, partially)."""
    root = Path(root or default_ledger_root())
    chk = LedgerCheck()
    for rep in verify_dir(root):
        name = Path(rep.file).name
        chk.info.append(f"{name}: {rep.rows} rows, chain {'intact' if rep.ok else 'BROKEN'}")
        chk.problems += [f"{name}: {p}" for p in rep.problems]
    led = Ledger(root)
    stages = led.read(StageRun)
    calls = led.read(ModelCall)
    by_stage: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in calls:
        if c.get("stage_run_id"):
            by_stage[c["stage_run_id"]].append(c)
    seen: set[str] = set()
    for s in stages:
        sid = s.get("stage_run_id")
        if sid in seen:
            chk.problems.append(f"stage_runs: duplicate stage_run_id {sid}")
        seen.add(sid)
        cs = by_stage.get(sid, [])
        if s.get("model_calls", 0) != len(cs):
            chk.problems.append(f"{sid}: model_calls={s.get('model_calls')} but {len(cs)} call rows")
        for f in TOKEN_FIELDS:
            vals = [c.get(f) for c in cs]
            want = None if any(v is None for v in vals) else sum(vals)
            if not cs:
                want = s.get(f)  # a stage with no calls may carry 0 or null
                if want not in (0, None):
                    chk.problems.append(f"{sid}: {f}={want} but the stage has no model calls")
                continue
            if s.get(f) != want:
                chk.problems.append(f"{sid}: {f}={s.get(f)} != sum over calls {want}")
        sc = _dec(s.get("cost_usd"))
        if cs:
            if any(c.get("cost_basis") == "unknown" for c in cs):
                if sc is not None or s.get("cost_basis") != "unknown":
                    chk.problems.append(f"{sid}: a call has unknown cost, so the stage must be unknown/null")
            else:
                total = sum((_dec(c.get("cost_usd")) or Decimal(0) for c in cs), Decimal(0))
                if sc != total:
                    chk.problems.append(f"{sid}: cost_usd={sc} != sum over calls {total}")
        elif sc not in (None, Decimal(0)):
            chk.problems.append(f"{sid}: cost_usd={sc} but the stage has no model calls")
    orphans = sorted(set(by_stage) - seen)
    for o in orphans:
        chk.warnings.append(f"model calls reference stage run {o}, which has no stage row (crashed stage?)")
    from harness.ledger.models import RoutingChange

    for rc in led.read(RoutingChange):
        cited = [
            sid
            for m in (rc.get("evidence_before") or []) + (rc.get("evidence_after") or [])
            for sid in m.get("stage_run_ids", [])
        ]
        for sid in cited:
            if sid not in seen:
                chk.problems.append(f"routing change {rc.get('change_id')}: cites unknown stage run {sid}")
        if not rc.get("measured_effect"):
            chk.warnings.append(f"routing change {rc.get('change_id')}: measured_effect still pending")
    chk.info.append(f"stage runs: {len(stages)}; model calls: {len(calls)} ({sum(map(len, by_stage.values()))} build)")
    return chk
