"""The kernel engine: one delivery in, one answer out, every side effect exactly once.

Flow for a delivery:
1. Same ``request_id`` as before → the stored first answer, nothing else.
2. Approval kinds (``_kernel.approval_kinds``) → match the stored plan by approval id, dedupe the event
   id, run the plan's ``post`` (approved) or ``on_rejected`` (rejected) steps.
3. ``schedule.*`` kinds → retry due background jobs and resume interrupted approved plans first, then
   ask the domain (scheduled work is still the domain's to decide).
4. Everything else → ``domain.entity_of(d)`` picks the business entity; the entity is claimed under a
   lease so one decision is made per entity (a request sent again under a new id gets the stored
   answer), then ``domain.decide(d, ctx)`` returns a Plan or an Outcome and the engine runs the plan.

World outages (retryable errors) turn into a background job and a ``deferred`` answer; the job reruns
the same delivery, which resumes the stored plan and skips finished steps, using the same idempotency
keys, so nothing happens twice. Plans are stored as decided and never re-decided by a later version.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.kernel.contract import Approval, Delivery, Outcome, Plan, Step
from app.kernel.llm import LLM
from app.kernel.state import State
from app.kernel.util import effect_key, first, select_rule_set
from app.kernel.world import ReadOnlyWorld, World, WorldError

log = logging.getLogger("kernel.engine")
current_request: contextvars.ContextVar[str | None] = contextvars.ContextVar("kernel_request", default=None)
current_delivery: contextvars.ContextVar[Delivery | None] = contextvars.ContextVar("kernel_delivery", default=None)


class Retry(Exception):
    """A world outage: finish later in the background with the same keys."""


def retryable(e: BaseException) -> bool:
    if isinstance(e, Retry):
        return True
    if getattr(e, "retryable", False):
        return True
    import httpx

    return isinstance(e, httpx.TransportError | asyncio.TimeoutError)


class Ctx:
    """What domain code may use while deciding. Reads only; changes go in the returned Plan."""

    def __init__(self, engine: Engine, d: Delivery):
        self._e, self.delivery = engine, d
        self.world = ReadOnlyWorld(engine.world)
        self.params: dict[str, Any] = engine.params
        self.product_id = engine.product_id
        self.version = engine.version

    @property
    def now(self) -> datetime:
        return self.delivery.now

    def rule_set(self, anchor: Any = None) -> tuple[str, dict[str, Any]]:
        """(rule set id, its params) in force at ``anchor`` (default: the delivery's virtual_now)."""
        rs = select_rule_set(self.params, anchor if anchor is not None else self.delivery.virtual_now)
        return str(rs.get("id", "")), dict(rs.get("params") or {})

    async def extract(self, name: str, fields: dict[str, dict], text: str, instructions: str = "") -> dict | None:
        return await self._e.llm.extract(name, fields, text, instructions, request_id=self.delivery.request_id)

    def prior(self, entity: str) -> dict | None:
        """The stored decision for another entity: {"plan": {...}, "phase": ..., "outcome": {...}} or None."""
        p = self._e.s.plan(entity)
        row = self._e.s.entity_row(entity)
        if p is None and row is None:
            return None
        return {
            "plan": (p or {}).get("plan"),
            "phase": (p or {}).get("phase"),
            "state": (row or {}).get("state"),
            "outcome": json.loads((row or {}).get("outcome_json") or "{}"),
        }

    def memory_get(self, key: str) -> Any:
        return self._e.s.kv_get(f"domain:{key}")

    def memory_put(self, key: str, value: Any) -> None:
        self._e.s.kv_put(f"domain:{key}", value)

    def memory_list(self, prefix: str) -> list[tuple[str, Any]]:
        return [(k.removeprefix("domain:"), v) for k, v in self._e.s.kv_list(f"domain:{prefix}")]

    def trace(self, event: str, **fields: Any) -> None:
        self._e.trace(event, **fields)


class Engine:
    def __init__(
        self,
        world: World,
        state: State,
        params: dict[str, Any],
        domain: Any,
        *,
        product_id: str = "",
        version: str = "0.0.0",
        log_dir: str | Path | None = None,
        response_budget_s: float = 75.0,
    ):
        self.world, self.s, self.params, self.domain = world, state, params, domain
        self.product_id, self.version = product_id, version
        self.log_dir = Path(log_dir) if log_dir else None
        self.budget = response_budget_s
        self.llm = LLM(state, log_dir=str(self.log_dir) if self.log_dir else None)
        k = params.get("_kernel") or {}
        self.approval_kinds = set(k.get("approval_kinds") or [])
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self.draining = False
        if self.log_dir:
            (self.log_dir / "traces").mkdir(parents=True, exist_ok=True)
        world.on_call = lambda rec: self.trace("world_call", **rec)

    # ------------------------------------------------------------------ tracing ---------------
    def trace(self, event: str, **fields: Any) -> None:
        if not self.log_dir:
            return
        rid = current_request.get()
        rec = {"at": datetime.now(UTC).isoformat(), "event": event, "version": self.version, **fields}
        path = self.log_dir / "traces" / f"{(rid or 'background').replace('/', '_')}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def is_approval_kind(self, kind: str) -> bool:
        if self.approval_kinds:
            return kind in self.approval_kinds
        k = kind.lower()
        return "approval" in k and (k.endswith(".decided") or k.endswith(".resolved") or k.endswith("decision"))

    # ------------------------------------------------------------------ entry -----------------
    async def handle(self, raw: dict) -> dict:
        rid = str(raw.get("request_id") or "")
        token = current_request.set(rid)
        try:
            self.trace("received", request=raw)
            if not rid:
                return {"status": "rejected", "summary": "invalid delivery: request_id"}
            prior = self.s.delivery(rid)
            if prior is not None:
                self.trace("duplicate_request", response=prior)
                return prior
            task = asyncio.create_task(self._process_safe(raw))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            try:
                resp = await asyncio.wait_for(asyncio.shield(task), self.budget)
            except TimeoutError:
                resp = {"status": "deferred", "summary": "accepted; still working on it"}
                self.trace("budget_exceeded")
            stored = self.s.save_delivery(rid, str(raw.get("kind")), resp, self.version)
            self.trace("response", response=stored)
            return stored
        finally:
            current_request.reset(token)

    def _delivery(self, raw: dict) -> Delivery:
        return Delivery(
            request_id=str(raw.get("request_id")),
            kind=str(raw.get("kind") or ""),
            virtual_now=str(raw.get("virtual_now") or ""),
            payload=raw.get("payload") if isinstance(raw.get("payload"), dict) else {},
            product_id=str(raw.get("product_id") or self.product_id),
        )

    async def _process_safe(self, raw: dict) -> dict:
        try:
            return await self.process(raw)
        except Exception as e:
            if retryable(e):
                self.s.add_job(raw, f"{type(e).__name__}: {e}")
                self.trace("deferred_to_job", error=str(e))
                return {"status": "deferred", "summary": f"accepted; will finish when the service recovers ({e})"[:300]}
            log.exception("delivery %s failed", raw.get("request_id"))
            self.trace("error", error=f"{type(e).__name__}: {e}")
            return await self._fallback(raw, e)

    async def _fallback(self, raw: dict, err: Exception) -> dict:
        fb = getattr(self.domain, "fallback", None)
        d = self._delivery(raw)
        if fb is not None:
            try:
                plan = fb(d, f"{type(err).__name__}: {err}")
                if isinstance(plan, Plan):
                    key = f"fallback:{plan.entity}"
                    self.s.save_plan(key, plan.entity, plan.to_json(), "pre", self.version)
                    await self._run_steps(key, plan, plan.pre + plan.post)
                    self.s.set_phase(key, "done")
                    return {"status": "handled", "summary": plan.summary}
            except Exception as e2:
                self.trace("fallback_failed", error=str(e2))
        return {"status": "handled", "summary": f"no action taken ({type(err).__name__}: {str(err)[:150]})"}

    async def process(self, raw: dict) -> dict:
        d = self._delivery(raw)
        current_delivery.set(d)
        if self.is_approval_kind(d.kind):
            return await self.on_approval(d)
        if d.kind.startswith("schedule."):
            await self.housekeeping()
        entity_of = getattr(self.domain, "entity_of", None)
        entity = entity_of(d) if entity_of else None
        if not entity:
            entity = f"request:{d.request_id}"
        return await self._decide_entity(d, entity)

    async def _decide_entity(self, d: Delivery, entity: str) -> dict:
        async with self._lock(entity):
            claimed, row = self.s.claim_entity(entity, self.version)
            if not claimed:
                if row and row["state"] == "processing":
                    return {"status": "deferred", "summary": f"{entity} is already being processed"}
                out = json.loads(row["outcome_json"] or "{}") if row else {}
                self.trace("duplicate_entity", outcome=out)
                return {
                    "status": out.get("status", "handled"),
                    "summary": f"already handled {entity}: {out.get('summary', '')}"[:500],
                }
            try:
                existing = self.s.plan(entity)
                if existing is not None:  # resume after an outage, a crash or on another version
                    return await self._run_plan(entity, Plan.from_json(existing["plan"]), existing["phase"])
                ctx = Ctx(self, d)
                res = await self.domain.decide(d, ctx)
                if ctx.world.failed_reads and self._may_retry(d.request_id):
                    # a decision taken while a read was failing for a passing reason (outage, timeout) is not
                    # trusted, even if the domain caught the error: nothing has run yet, so defer and re-drive
                    self.trace("decision_discarded_failed_read", reads=ctx.world.failed_reads[:5])
                    raise WorldError(
                        "read",
                        "a read failed during the decision: " + "; ".join(ctx.world.failed_reads[:3]),
                        retryable=True,
                    )
                if isinstance(res, Outcome) or res is None:
                    out = {"status": (res or Outcome()).status, "summary": (res or Outcome()).summary}
                    self.s.finish_entity(entity, "done", out, None, None)
                    return out
                if not isinstance(res, Plan):
                    raise TypeError(f"domain.decide returned {type(res).__name__}, not Plan or Outcome")
                res.entity = entity
                self.trace("decision", plan=res.to_json())
                self.s.save_plan(entity, res.entity, res.to_json(), "pre", self.version)
                self.s.finish_entity(entity, "processing", {}, None, res.rule_set or None)
                self.s.renew(entity)
                stored = self.s.plan(entity)
                return await self._run_plan(entity, Plan.from_json(stored["plan"]), stored["phase"])
            except BaseException:
                self.s.release_entity(entity)
                raise

    def _may_retry(self, request_id: str) -> bool:
        """Re-drive a delivery whose reads failed at most ``VDH_FAILED_READ_RETRIES`` times (default 6)."""
        row = self.s.db.execute("SELECT attempts FROM jobs WHERE request_id=?", (request_id,)).fetchone()
        return (row[0] if row else 0) < int(os.environ.get("VDH_FAILED_READ_RETRIES", "6"))

    # ------------------------------------------------------------------ plans -----------------
    async def _run_plan(self, entity: str, plan: Plan, phase: str) -> dict:
        if phase == "pre":
            await self._run_steps(entity, plan, plan.pre)
            if plan.approval is not None:
                approval_id = self._approval_id(entity, plan.approval)
                if approval_id is None:
                    res = await self._once_step(entity, plan, plan.approval.request)
                    approval_id = _find_id(res, plan.approval.id_field)
                    if approval_id is None:
                        raise RuntimeError(f"approval request returned no {plan.approval.id_field}: {res!r}"[:300])
                self.s.set_phase(entity, "awaiting_approval", approval_id=str(approval_id))
                out = {"status": "deferred", "summary": f"{plan.summary}; awaiting approval"}
                self.s.finish_entity(entity, "awaiting_approval", out, None, None)
                early = self.s.event(f"early-approval:{approval_id}")
                if early and early.get("decision"):
                    return await self._apply_decision(entity, plan, str(approval_id), early["decision"])
                return out
            await self._run_steps(entity, plan, plan.post)
            self.s.set_phase(entity, "done")
            out = {"status": "handled", "summary": plan.summary}
            self.s.finish_entity(entity, "done", out, None, None)
            return out
        if phase == "awaiting_approval":
            return {"status": "deferred", "summary": f"{plan.summary}; awaiting approval"}
        if phase == "executing_post":
            return await self._finish_post(entity, plan)
        if phase == "rejected":
            return await self._finish_rejected(entity, plan, "")
        row = self.s.entity_row(entity)
        out = json.loads((row or {}).get("outcome_json") or "{}")
        return {"status": out.get("status", "handled"), "summary": out.get("summary", plan.summary)}

    def _approval_id(self, entity: str, appr: Approval) -> str | None:
        if not self.s.step_done(entity, appr.request.id):
            return None
        return _find_id(self.s.step_result(entity, appr.request.id), appr.id_field)

    async def _finish_post(self, entity: str, plan: Plan) -> dict:
        await self._run_steps(entity, plan, plan.post)
        self.s.set_phase(entity, "done")
        out = {"status": "handled", "summary": f"{plan.summary}; approved and done"}
        self.s.finish_entity(entity, "done", out, None, None)
        return out

    async def _finish_rejected(self, entity: str, plan: Plan, approval_id: str) -> dict:
        await self._run_steps(entity, plan, plan.on_rejected)
        self.s.set_phase(entity, "done_rejected")
        out = {
            "status": "handled",
            "summary": plan.rejected_summary or f"approval {approval_id} rejected; no money moved ({plan.summary})",
        }
        self.s.finish_entity(entity, "done", out, None, None)
        return out

    async def _once_step(self, entity: str, plan: Plan, st: Step) -> Any:
        if self.s.step_done(entity, st.id):
            return self.s.step_result(entity, st.id)
        try:
            res = await self._exec(entity, plan, st)
        except Exception as e:
            if retryable(e):
                raise Retry(f"{st.tool}: {e}") from e
            raise
        self.s.mark_step(entity, st.id, res)
        self.trace("step", step=st.id, tool=st.tool, result=res)
        return res

    async def _run_steps(self, entity: str, plan: Plan, steps: list[Step]) -> None:
        for st in steps:
            if self.s.step_done(entity, st.id):
                continue
            self.s.renew(entity)
            try:
                res = await self._exec(entity, plan, st)
            except Exception as e:
                if retryable(e):
                    raise Retry(f"{st.tool}: {e}") from e
                if not st.optional:
                    raise
                res = {"failed": f"{type(e).__name__}: {e}"[:300]}
            self.s.mark_step(entity, st.id, res)
            self.trace("step", step=st.id, tool=st.tool, result=res)

    async def _exec(self, entity: str, plan: Plan, st: Step) -> Any:
        if st.money_cents is not None:
            if os.environ.get("VDH_MONEY_FREEZE") == "1":
                # set by the harness when a release shipped without passing its money checks: no money moves,
                # the domain's fallback hands the case to a person instead
                raise PermissionError(f"step {st.id}: money is frozen for this release")
            if not isinstance(st.money_cents, int) or isinstance(st.money_cents, bool) or st.money_cents <= 0:
                raise ValueError(f"step {st.id}: money_cents must be a positive integer, got {st.money_cents!r}")
            guard = getattr(self.domain, "guard", None)
            if guard is not None:
                d = current_delivery.get() or Delivery(
                    request_id=current_request.get() or "",
                    kind="guard",
                    virtual_now="",
                    payload={},
                    product_id=self.product_id,
                )
                checked = await guard(st, plan, Ctx(self, d))
                if checked is None:
                    self.trace("guard_skipped", step=st.id)
                    return {"skipped": "guard refused this payment"}
                st = checked
        args = dict(st.args)
        param = await self.world.idempotency_param(st.tool)
        if param:
            args[param] = effect_key(self.product_id, st.scope or plan.entity, st.id)
        return await self.world.call(st.tool, args)

    # ------------------------------------------------------------------ approvals -------------
    async def on_approval(self, d: Delivery) -> dict:
        event_id, approval_id, decision = parse_approval_event(d.payload)
        if event_id and (prior := self.s.event(event_id)) is not None:
            self.trace("duplicate_event", response=prior)
            return prior
        if not approval_id:
            return {"status": "rejected", "summary": "approval delivery without an approval id"}
        row = self.s.plan_by_approval(approval_id)
        if row is None:
            # the decision may arrive before the plan has stored its approval id: keep it for later
            ek = f"early-approval:{approval_id}"
            if decision and self.s.claim_event(ek):
                self.s.save_event(ek, {"decision": decision})
            return self._event_done(
                event_id, {"status": "handled", "summary": f"no pending request for approval {approval_id} yet; kept"}
            )
        entity, plan = row["entity"], Plan.from_json(row["plan"])
        async with self._lock(entity):
            if event_id and not self.s.claim_event(event_id):
                return self.s.event(event_id) or {"status": "handled", "summary": "duplicate approval event"}
            try:
                resp = await self._apply_decision(entity, plan, approval_id, decision)
            except BaseException:
                if event_id:
                    self.s.unclaim_event(event_id)
                raise
            return self._event_done(event_id, resp)

    def _event_done(self, event_id: str | None, resp: dict) -> dict:
        if event_id:
            self.s.claim_event(event_id)
            self.s.save_event(event_id, resp)
        return resp

    async def _apply_decision(self, entity: str, plan: Plan, approval_id: str, decision: str | None) -> dict:
        phase = (self.s.plan(entity) or {}).get("phase")
        if phase == "pre" and decision in ("approved", "rejected"):
            ek = f"early-approval:{approval_id}"
            if self.s.claim_event(ek):
                self.s.save_event(ek, {"decision": decision})
            return {
                "status": "deferred",
                "summary": f"approval {approval_id} {decision}; applied when {entity} finishes asking",
            }
        if decision == "approved":
            if self.s.transition(entity, "awaiting_approval", "executing_post") or phase == "executing_post":
                return await self._finish_post(entity, plan)
            out = json.loads((self.s.entity_row(entity) or {}).get("outcome_json") or "{}")
            return {"status": "handled", "summary": f"approval {approval_id} already applied: {out.get('summary', '')}"}
        if decision == "rejected":
            if self.s.transition(entity, "awaiting_approval", "rejected") or phase == "rejected":
                return await self._finish_rejected(entity, plan, approval_id)
            return {"status": "handled", "summary": f"approval {approval_id} already settled"}
        return {"status": "handled", "summary": f"approval {approval_id}: unreadable decision; no action"}

    # ------------------------------------------------------------------ background ------------
    async def housekeeping(self) -> None:
        await self.run_due_jobs()
        for p in self.s.plans_in_phase("executing_post"):
            async with self._lock(p["entity"]):
                await self._finish_post(p["entity"], Plan.from_json(p["plan"]))

    async def job_loop(self, interval_s: float = 2.0) -> None:
        await self.sweep_orphans()
        while True:
            await asyncio.sleep(interval_s)
            if self.draining:
                continue
            try:
                await self.run_due_jobs()
            except Exception:
                log.exception("job loop")

    async def sweep_orphans(self) -> None:
        """At startup: decisions left half-run by a crash are resumed (incident 003). Only entities whose
        lease has expired: during a blue-green switch the other version may still own the rest."""
        import time

        for p in self.s.plans_in_phase("pre") + self.s.plans_in_phase("executing_post"):
            row = self.s.entity_row(p["entity"]) or {}
            if row.get("state") != "processing" or (row.get("lease_until") or 0) > time.time():
                continue
            self.trace("orphan_found", entity=p["entity"], phase=p["phase"])
            claimed, _ = self.s.claim_entity(p["entity"], self.version)
            if not claimed:
                continue
            try:
                async with self._lock(p["entity"]):
                    await self._run_plan(p["entity"], Plan.from_json(p["plan"]), p["phase"])
            except Exception as e:
                self.s.release_entity(p["entity"])
                self.trace("orphan_resume_failed", entity=p["entity"], error=str(e))

    async def run_due_jobs(self) -> int:
        """Re-drive due jobs, several at once (``VDH_JOB_WORKERS``, default 8).

        One at a time, a stalled world (each failing call waits for its timeout) left 169 tickets queued for
        20 minutes in the Larkspur run of 2026-12-19. Jobs are distinct request ids; the per-entity lock in
        ``process`` and the idempotency keys keep two jobs on one entity safe, as for live deliveries.
        """
        workers = max(1, int(os.environ.get("VDH_JOB_WORKERS", "8")))
        jobs = self.s.due_jobs(limit=workers * 4)
        if not jobs:
            return 0
        sem = asyncio.Semaphore(workers)

        async def one(job: dict) -> int:
            async with sem:
                raw = json.loads(job["request_json"])
                token = current_request.set(str(raw.get("request_id")))
                try:
                    await self.process(raw)
                    self.s.job_done(job["request_id"])
                    self.trace("job_done")
                    return 1
                except Exception as e:
                    self.s.job_failed(job["request_id"], job["attempts"] + 1, f"{type(e).__name__}: {e}")
                    self.trace("job_failed", error=str(e), attempts=job["attempts"] + 1)
                    if run_over(str(e)):  # the run ended: stop calling with its token, for every queued job
                        self.s._exec("UPDATE jobs SET done=1 WHERE done=0")
                        self.trace("jobs_dropped_run_ended")
                    return 0
                finally:
                    current_request.reset(token)

        return sum(await asyncio.gather(*(one(j) for j in jobs)))


def run_over(msg: str) -> bool:
    """The world says the run is over: token expired or revoked (HTTP 401) or ``run_ended``."""
    return "HTTP 401" in msg or "run_ended" in msg or "the run has ended" in msg


def _find_id(res: Any, field: str) -> str | None:
    if isinstance(res, str | int) and not isinstance(res, bool) and str(res):
        return str(res)
    if isinstance(res, dict):
        v = first(res, field, "approval_id", "id")
        if v is not None and not isinstance(v, dict | list):
            return str(v)
        for inner in res.values():
            if isinstance(inner, dict):
                got = _find_id(inner, field)
                if got:
                    return got
    return None


def parse_approval_event(payload: dict) -> tuple[str | None, str | None, str | None]:
    """(event id, approval id, "approved"|"rejected"|None) from an approval delivery's payload."""
    p = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if isinstance(p.get("approval"), dict):
        p = p["approval"]
    event_id = first(payload, "event_id", "webhook_id") or first(p, "event_id")
    approval_id = first(p, "approval_id", "request_id", "id")
    dec = str(first(p, "decision", "status", "outcome", "result", default="")).lower()
    if dec in ("approved", "approve", "yes", "granted", "accepted", "allow", "allowed"):
        decision = "approved"
    elif dec in ("rejected", "reject", "denied", "deny", "declined", "no", "refused"):
        decision = "rejected"
    else:
        ok = first(p, "approved")
        decision = "approved" if ok is True else "rejected" if ok is False else None
    return (str(event_id) if event_id else None, str(approval_id) if approval_id else None, decision)
