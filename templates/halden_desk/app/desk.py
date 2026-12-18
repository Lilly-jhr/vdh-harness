"""Delivery flows: ticket.created, approval.decided, schedule.*, ticket updates and unknown kinds.

A decided ticket becomes a stored *plan* of steps. Steps run in order and each finished step is
recorded, so a plan resumed after an outage (or by another version) skips what already happened.
Every world write carries an idempotency key derived from ticket/order/line/action, never from the
request id or the version, so the world dedupes a step that ran but was not recorded.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import extract as extract_mod
from app import policy as pol
from app.model import Decision, Extracted, Order, ReturnItem, Ticket
from app.state import State
from app.world_adapter import ToolMissing, WorldAdapter, parse_approval_event

log = logging.getLogger("halden.desk")

current_request: contextvars.ContextVar[str | None] = contextvars.ContextVar("halden_request", default=None)

STOP = {
    "the",
    "and",
    "for",
    "with",
    "set",
    "kit",
    "pack",
    "pair",
    "mens",
    "womens",
    "men's",
    "women's",
    "size",
    "person",
    "two",
    "one",
    "new",
    "of",
    "a",
    "in",
}


def _load_salts() -> dict[str, str]:
    """Operator corrections: tickets re-decided after a fix get fresh effect keys (key_salts.json by state.db)."""
    db = os.environ.get("VDH_STATE_DB")
    p = Path(db).with_name("key_salts.json") if db else None
    try:
        return json.loads(p.read_text()) if p and p.is_file() else {}
    except (OSError, ValueError):
        return {}


KEY_SALTS = _load_salts()


def key(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts)
    salt = next((KEY_SALTS[str(p)] for p in parts if str(p) in KEY_SALTS), "")
    if salt:
        raw += f"|rev:{salt}"
    return "halden-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def norm_text(t: str) -> str:
    return " ".join(t.lower().split())


class Retry(Exception):
    pass


class Desk:
    def __init__(
        self,
        adapter: WorldAdapter,
        state: State,
        policy: dict,
        *,
        version: str = "0.0.0",
        log_dir: str | Path | None = None,
        response_budget_s: float = 75.0,
    ):
        self.w, self.s, self.policy, self.version = adapter, state, policy, version
        self.log_dir = Path(log_dir) if log_dir else None
        self.budget = response_budget_s
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self.draining = False
        if self.log_dir:
            (self.log_dir / "traces").mkdir(parents=True, exist_ok=True)
        adapter.on_call = lambda rec: self.trace("world_call", **rec)

    # ------------------------------------------------------------------ tracing ---------------
    def trace(self, event: str, **fields: Any) -> None:
        rid = current_request.get()
        if not self.log_dir:
            return
        rec = {"at": datetime.now(UTC).isoformat(), "event": event, "version": self.version, **fields}
        path = self.log_dir / "traces" / f"{(rid or 'background').replace('/', '_')}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    # ------------------------------------------------------------------ entry -----------------
    async def handle(self, d: dict) -> dict:
        rid = str(d.get("request_id") or "")
        token = current_request.set(rid)
        try:
            self.trace("received", request=d)
            if not rid:
                return {"status": "rejected", "summary": "invalid delivery: request_id"}
            prior = self.s.delivery(rid)
            if prior is not None:
                self.trace("duplicate_request", response=prior)
                return prior
            task = asyncio.create_task(self._process_safe(d))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            try:
                resp = await asyncio.wait_for(asyncio.shield(task), self.budget)
            except TimeoutError:
                resp = {"status": "deferred", "summary": "accepted; still working on it"}
                self.trace("budget_exceeded")
            stored = self.s.save_delivery(rid, str(d.get("kind")), resp, self.version)
            self.trace("response", response=stored)
            return stored
        finally:
            current_request.reset(token)

    async def _process_safe(self, d: dict) -> dict:
        try:
            return await self.process(d)
        except Retry as e:
            self.s.add_job(d, str(e))
            self.trace("deferred_to_job", error=str(e))
            return {"status": "deferred", "summary": f"accepted; will finish when the service recovers ({e})"[:300]}
        except Exception as e:
            if _retryable(e):
                self.s.add_job(d, f"{type(e).__name__}: {e}")
                self.trace("deferred_to_job", error=str(e))
                return {"status": "deferred", "summary": "accepted; a service is unavailable, retrying"}
            log.exception("delivery %s failed", d.get("request_id"))
            self.trace("error", error=f"{type(e).__name__}: {e}")
            return await self._safe_fallback(d, e)

    async def _safe_fallback(self, d: dict, err: Exception) -> dict:
        tid = _ticket_id(d.get("payload") or {})
        if tid and d.get("kind") == "ticket.created":
            try:
                await self.w.note(
                    tid,
                    f"Automated desk could not process this ticket ({type(err).__name__}); handing to a person.",
                    key(tid, "fallback-note"),
                )
                await self.w.set_status(tid, "with_person", key(tid, "status", "with_person"))
            except Exception as e2:
                self.trace("fallback_failed", error=str(e2))
            return {"status": "handled", "summary": f"handed to a person after an error ({type(err).__name__})"}
        return {"status": "handled", "summary": f"no action taken ({type(err).__name__}: {str(err)[:150]})"}

    async def process(self, d: dict) -> dict:
        kind = str(d.get("kind") or "")
        payload = d.get("payload") or {}
        if kind == "ticket.created":
            return await self.on_ticket(d, payload)
        if kind in ("approval.decided", "teamchat.decided"):
            return await self.on_approval(payload)
        if kind in ("refund.settled", "payments.settled"):
            return self.on_settled(payload)
        if kind.startswith("schedule."):
            return await self.on_schedule(kind)
        if kind.startswith("ticket.") and _ticket_id(payload):
            return await self.on_ticket_update(d, payload)
        if _ticket_id(payload):
            tid = _ticket_id(payload)
            await self.w.note(tid, f"Unsupported delivery kind {kind!r}; handing to a person.", key(tid, "unk", kind))
            await self.w.set_status(tid, "with_person", key(tid, "status", "with_person"))
            return {"status": "handled", "summary": f"unsupported kind {kind}; ticket {tid} handed to a person"}
        return {"status": "rejected", "summary": f"unsupported delivery kind {kind!r}"}

    # ------------------------------------------------------------------ background ------------
    async def job_loop(self, interval_s: float = 2.0) -> None:
        while True:
            await asyncio.sleep(interval_s)
            if self.draining:
                continue
            try:
                await self.run_due_jobs()
            except Exception:
                log.exception("job loop")

    async def run_due_jobs(self) -> int:
        done = 0
        for job in self.s.due_jobs():
            d = json.loads(job["request_json"])
            token = current_request.set(str(d.get("request_id")))
            try:
                await self.process(d)
                self.s.job_done(job["request_id"])
                self.trace("job_done")
                done += 1
            except Exception as e:
                self.s.job_failed(job["request_id"], job["attempts"] + 1, f"{type(e).__name__}: {e}")
                self.trace("job_failed", error=str(e), attempts=job["attempts"] + 1)
            finally:
                current_request.reset(token)
        return done

    # ------------------------------------------------------------------ tickets ---------------
    async def _load_ticket(self, payload: dict) -> Ticket:
        tid = _ticket_id(payload)
        embedded = self.w.parse_ticket(
            payload.get("ticket") if isinstance(payload.get("ticket"), dict) else payload, tid
        )
        if not tid:
            return embedded
        try:
            fresh = await self.w.get_ticket(tid)
        except ToolMissing:
            return embedded
        except Exception as e:
            if _retryable(e):
                if embedded.text:
                    return embedded
                raise Retry(f"helpdesk unavailable: {e}") from e
            return embedded
        fresh.id = fresh.id or tid
        fresh.text = fresh.text or embedded.text
        fresh.customer_email = fresh.customer_email or embedded.customer_email
        fresh.created_at = fresh.created_at or embedded.created_at
        fresh.order_ref = fresh.order_ref or embedded.order_ref
        return fresh

    async def on_ticket(self, d: dict, payload: dict) -> dict:
        tid = _ticket_id(payload)
        if not tid:
            return {"status": "rejected", "summary": "invalid ticket.created: no ticket id"}
        async with self._lock(tid):
            claimed, row = self.s.claim_ticket(tid, self.version)
            if not claimed:
                if row and row["state"] == "processing":
                    return {"status": "deferred", "summary": f"ticket {tid} is already being processed"}
                out = json.loads(row["outcome_json"] or "{}") if row else {}
                self.trace("duplicate_ticket", outcome=out)
                return {
                    "status": out.get("status", "handled"),
                    "summary": f"already handled ticket {tid}: {out.get('summary', '')}"[:500],
                }
            try:
                resp = await self._decide_and_run(d, tid, payload)
            except BaseException:
                self.s.release_ticket(tid)
                raise
            return resp

    async def _decide_and_run(self, d: dict, tid: str, payload: dict) -> dict:
        existing = self.s.plan(tid)
        if existing is not None:  # resume (outage, crash, other version)
            return await self._run_plan(tid, existing["plan"], existing["phase"])
        ticket = await self._load_ticket(payload)
        ticket.id = tid
        text = ticket.text or ""
        ex = await self._extract(text)
        self.trace("extracted", extracted=ex.__dict__)
        chash = hashlib.sha256(f"{(ticket.customer_email or '').lower()}|{norm_text(text)}".encode()).hexdigest()
        anchor = ticket.created_at or d.get("virtual_now")
        rs = pol.select_rule_set(self.policy, anchor)
        params = rs["params"]
        ticket_day = pol.parse_day(anchor) or pol.parse_day(d.get("virtual_now"))
        notes: list[str] = []
        if ex.injection:
            notes.append("Ignored an embedded instruction in the customer's message; the policy decides.")

        dup = self.s.ticket_by_hash(chash, tid) if text.strip() else None
        if dup is not None:
            plan = self._plan_simple(
                tid,
                None,
                rs["id"],
                "duplicate",
                ["R6"],
                "solved",
                note=f"Same request as ticket {dup['ticket_id']}, which is already handled; no new action.",
                reply=None,
                extra_notes=notes,
            )
            return await self._start(tid, plan, chash)

        # R11 from the text first: safety and legal go to a person before anything else
        early = pol.hand_to_person_reasons(ex, None, None, params)
        if early:
            plan = self._plan_person(tid, None, rs["id"], early, ex, notes)
            return await self._start(tid, plan, chash)

        if ex.unclear:  # the two readers disagree on whose fault it is: a person decides, no money moves
            plan = self._plan_simple(
                tid,
                None,
                rs["id"],
                "hand_to_person",
                [],
                "with_person",
                reply=None,
                note=f"Handed to a person: {ex.unclear}.",
                extra_notes=notes,
            )
            return await self._start(tid, plan, chash)

        order, why = await self._identify(ticket, ex)
        if order is None:
            if why == "ambiguous_order":
                reply = pol._reply(
                    "Thanks for your message. We found more than one order for your email. Which "
                    "order is this about? Please reply with the order number (R9)."
                )
            else:
                reply = pol.ask_identification_reply()
            plan = self._plan_simple(
                tid,
                None,
                rs["id"],
                "ask_identification",
                ["R9"],
                "waiting_on_customer",
                reply=reply,
                note=f"Identification needed ({why}).",
                extra_notes=notes,
            )
            return await self._start(tid, plan, chash)

        returns = None
        who = _returning_customer(order, ticket)
        if who:
            try:
                returns = await self.w.customer_returns(who, 90)
            except Exception as e:
                if _retryable(e):
                    raise Retry(f"helpdesk returns lookup unavailable: {e}") from e
                notes.append(f"Could not read the customer's return history ({str(e)[:100]}).")
        reasons = pol.hand_to_person_reasons(ex, order, returns, params)
        if reasons:
            plan = self._plan_person(tid, order.id, rs["id"], reasons, ex, notes)
            return await self._start(tid, plan, chash)

        items = match_items(order, text)
        if not items:
            plan = self._plan_simple(
                tid,
                order.id,
                rs["id"],
                "which_item",
                ["R9"],
                "waiting_on_customer",
                reply=pol.which_item_reply([ln.name for ln in order.lines]),
                note="Could not tell which item is being returned.",
                extra_notes=notes,
            )
            return await self._start(tid, plan, chash)

        dec = pol.decide(order, items, ex, params, ticket_day)
        if dec.action == "replacement":
            ok = await self._once(
                tid,
                "replacement",
                lambda: self.w.replacement(
                    order.id, items[0].line.id, key(tid, order.id, items[0].line.id, "replacement")
                ),
            )
            if not ok:
                notes.append("Replacement out of stock; refunding in full under R3.")
                dec = pol.decide(order, items, ex, params, ticket_day, replacement_unavailable=True)
        self.trace(
            "decision",
            rule_set=rs["id"],
            action=dec.action,
            rules=dec.rules,
            amount_cents=dec.amount_cents,
            needs_approval=dec.needs_approval,
            detail=dec.detail,
        )
        plan = self._plan_from_decision(tid, order, items, dec, rs["id"], params, notes, ticket)
        return await self._start(tid, plan, chash)

    async def _extract(self, text: str) -> Extracted:
        h = hashlib.sha256(norm_text(text).encode()).hexdigest()
        cached = self.s.cached_extraction(h)
        if cached:
            known = set(Extracted.__dataclass_fields__)
            return Extracted(**{k: v for k, v in cached.items() if k in known})
        ex = await extract_mod.extract(text)
        if ex.source != "heuristic-fallback":  # a passing model failure must not stick to this text
            self.s.cache_extraction(h, ex.__dict__)
        return ex

    async def _identify(self, ticket: Ticket, ex: Extracted) -> tuple[Order | None, str]:
        refs = [r for r in [ticket.order_ref, *ex.order_refs] if r]
        for ref in dict.fromkeys(refs):
            order = await self._try_order(ref)
            if order is not None:
                return order, "order_number"
        emails = [e.lower() for e in [ticket.customer_email, *ex.emails] if e]
        candidates: list[Order] = []
        for em in dict.fromkeys(emails):
            try:
                ids = await self.w.find_orders(em)
            except Exception as e:
                if _retryable(e):
                    raise Retry(f"payments unavailable: {e}") from e
                ids = []
            for oid in ids[:8]:
                o = await self._try_order(oid)
                if o is not None and (o.email is None or o.email == em):
                    candidates.append(o)
            if candidates:
                break
        if not candidates:
            return None, "no order number and no order matches the email"
        if len(candidates) == 1:
            return candidates[0], "email"
        matching = [o for o in candidates if match_items(o, ticket.text, strict=True)]
        if len(matching) == 1:
            return matching[0], "email+item"
        return None, "ambiguous_order"

    async def _try_order(self, ref: str) -> Order | None:
        try:
            return await self.w.get_order(ref)
        except Exception as e:
            if _retryable(e):
                raise Retry(f"payments unavailable: {e}") from e
            return None

    # ------------------------------------------------------------------ plan building ---------
    def _plan_simple(
        self,
        tid: str,
        order_id: str | None,
        rs: str,
        action: str,
        rules: list[str],
        status: str,
        *,
        reply: str | None,
        note: str | None,
        extra_notes: list[str],
    ) -> dict:
        steps: list[dict] = []
        for i, n in enumerate([*extra_notes, *([note] if note else [])]):
            steps.append({"id": f"note{i}", "op": "note", "text": n})
        if reply:
            steps.append({"id": "reply", "op": "reply", "text": reply})
        steps.append({"id": f"status-{status}", "op": "set_status", "status": status})
        summary = (f"{','.join(rules)}: " if rules else "") + f"{action.replace('_', ' ')}; ticket {tid} {status}"
        return {
            "ticket_id": tid,
            "order_id": order_id,
            "rule_set": rs,
            "action": action,
            "rules": rules,
            "pre": steps,
            "post": [],
            "final_status": status,
            "summary": summary,
        }

    def _plan_person(
        self, tid: str, order_id: str | None, rs: str, reasons: list[str], ex: Extracted, notes: list[str]
    ) -> dict:
        quotes = "; ".join(f'"{q}"' for q in ex.quotes.values())
        note = "Handed to a person (R11): " + ", ".join(reasons) + (f". Evidence: {quotes}" if quotes else "") + "."
        p = self._plan_simple(
            tid, order_id, rs, "hand_to_person", ["R11"], "with_person", reply=None, note=note, extra_notes=notes
        )
        p["summary"] = f"R11: handed to a person ({', '.join(reasons)}); ticket {tid} with_person"
        return p

    def _plan_from_decision(
        self,
        tid: str,
        order: Order,
        items: list[ReturnItem],
        dec: Decision,
        rs: str,
        params: dict,
        notes: list[str],
        ticket: Ticket,
    ) -> dict:
        rules = ",".join(dec.rules)
        if dec.action in ("decline", "offer", "hand_to_person", "exchange") or (
            dec.action == "replacement" and not dec.splits
        ):
            pre: list[dict] = [{"id": f"note{i}", "op": "note", "text": n} for i, n in enumerate(notes)]
            if dec.note:
                pre.append({"id": "note-dec", "op": "note", "text": dec.note})
            first = items[0].line
            if dec.action == "exchange":
                pre.append(
                    {"id": "exchange", "op": "exchange", "order_id": order.id, "line_id": first.id, "sku": first.sku}
                )
                pre.append({"id": "label", "op": "label", "order_id": order.id, "line_id": first.id, "free": False})
            if dec.action == "replacement":
                pre.append({"id": "label", "op": "label", "order_id": order.id, "line_id": first.id, "free": True})
            if dec.reply:
                pre.append({"id": "reply", "op": "reply", "text": dec.reply})
            pre.append({"id": f"status-{dec.status}", "op": "set_status", "status": dec.status})
            summary = f"{rules}: {dec.action}"
            if dec.action == "offer":
                summary += f" store credit {pol.dollars(dec.amount_cents)} or exchange"
            return {
                "ticket_id": tid,
                "order_id": order.id,
                "rule_set": rs,
                "action": dec.action,
                "rules": dec.rules,
                "pre": pre,
                "post": [],
                "final_status": dec.status,
                "summary": f"{summary}; ticket {tid} {dec.status}",
            }

        money_steps = []
        reason = f"{rules} ticket {tid}"
        customer = _returning_customer(order, ticket)
        for sp in dec.splits:
            line = order.shipping_line_id if sp.line_id == "__shipping__" else sp.line_id
            money_steps.append(
                {
                    "id": f"{dec.action}-{sp.line_id}",
                    "op": dec.action,
                    "order_id": order.id,
                    "line_id": line,
                    "amount": sp.amount_cents,
                    "reason": reason,
                    "customer": customer if dec.action == "credit" else None,
                }
            )
        paid = sum(sp.amount_cents for sp in dec.splits)
        if paid != dec.amount_cents:  # splits (shipping included) must add up to exactly what was decided
            return self._plan_simple(
                tid,
                order.id,
                rs,
                "hand_to_person",
                dec.rules,
                "with_person",
                reply=None,
                note=(
                    f"Payments ({pol.dollars(paid)}) do not add up to the decided amount "
                    f"({pol.dollars(dec.amount_cents)}); handing to a person, no money moved."
                ),
                extra_notes=notes,
            )
        halden_err = "R3" in dec.rules
        post = [
            {"id": "label", "op": "label", "order_id": order.id, "line_id": items[0].line.id, "free": halden_err},
            *money_steps,
            {
                "id": "reply",
                "op": "reply",
                "text": pol.approval_reply(dec.reply, dec.rules) if dec.needs_approval else dec.reply,
            },
            {"id": f"status-{dec.status}", "op": "set_status", "status": dec.status},
        ]
        pre = [{"id": f"note{i}", "op": "note", "text": n} for i, n in enumerate(notes)]
        verb = "refund" if dec.action == "refund" else "store credit"
        summary = f"{rules}: {verb} {pol.dollars(dec.amount_cents)}"
        plan = {
            "ticket_id": tid,
            "order_id": order.id,
            "rule_set": rs,
            "action": dec.action,
            "rules": dec.rules,
            "amount_cents": dec.amount_cents,
            "final_status": dec.status,
        }
        if dec.needs_approval:
            items_txt = ", ".join(i.label for i in items)
            pre += [
                {
                    "id": "approval",
                    "op": "request_approval",
                    "amount": dec.amount_cents,
                    "channel": params.get("approval_channel", "refund-approvals"),
                    "subject": tid,
                    "reason": f"Ticket {tid}, order {order.id}: {verb} of {pol.dollars(dec.amount_cents)} for "
                    f"{items_txt} under {rules}. Above the {pol.dollars(params['approval_limit_cents'])} "
                    "limit (R10).",
                },
                {
                    "id": "note-approval",
                    "op": "note",
                    "text": f"Waiting for approval in {params.get('approval_channel')} for {verb} of "
                    f"{pol.dollars(dec.amount_cents)} ({rules}).",
                },
            ]
            plan.update(pre=pre, post=post, summary=summary + f" awaiting approval; ticket {tid}")
        else:
            plan.update(pre=pre + post, post=[], summary=summary + f"; ticket {tid} {dec.status}")
        return plan

    # ------------------------------------------------------------------ plan execution --------
    async def _start(self, tid: str, plan: dict, chash: str | None) -> dict:
        self.s.save_plan(tid, plan.get("order_id"), plan, "pre", self.version)
        stored = self.s.plan(tid)
        self.s.finish_ticket(tid, "processing", {}, chash, plan.get("rule_set"))
        self.s.renew(tid)
        return await self._run_plan(tid, stored["plan"], stored["phase"])

    async def _run_plan(self, tid: str, plan: dict, phase: str) -> dict:
        if phase == "pre":
            await self._run_steps(tid, plan, plan["pre"])
            if plan["post"]:
                approval_id = self.s.step_result(tid, "approval")
                self.s.set_phase(tid, "awaiting_approval", approval_id=approval_id)
                out = {"status": "deferred", "summary": plan["summary"]}
                self.s.finish_ticket(tid, "awaiting_approval", out, None, None)
                early = self.s.event(f"early-approval:{approval_id}") if approval_id else None
                if early and early.get("decision"):
                    return await self._apply_decision(tid, plan, str(approval_id), early["decision"])
                return out
            self.s.set_phase(tid, "done")
            out = {"status": "handled", "summary": plan["summary"]}
            self.s.finish_ticket(tid, "done", out, None, None)
            return out
        if phase == "awaiting_approval":
            return {"status": "deferred", "summary": plan["summary"]}
        if phase == "executing_post":
            return await self._finish_post(tid, plan)
        row = self.s.ticket(tid)
        out = json.loads(row["outcome_json"] or "{}") if row else {}
        return {"status": out.get("status", "handled"), "summary": out.get("summary", plan["summary"])}

    async def _finish_post(self, tid: str, plan: dict) -> dict:
        await self._run_steps(tid, plan, plan["post"])
        self.s.set_phase(tid, "done")
        summary = plan["summary"].replace("awaiting approval", "approved and paid")
        out = {"status": "handled", "summary": f"{summary}; ticket {tid} {plan['final_status']}"}
        self.s.finish_ticket(tid, "done", out, None, None)
        return out

    async def _once(self, tid: str, step: str, fn) -> Any:
        if self.s.step_done(tid, step):
            return self.s.step_result(tid, step)
        try:
            res = await fn()
        except Exception as e:
            if _retryable(e):
                raise Retry(f"{step}: {e}") from e
            raise
        self.s.mark_step(tid, step, res)
        return res

    async def _run_steps(self, tid: str, plan: dict, steps: list[dict]) -> None:
        for st in steps:
            sid = st["id"]
            if self.s.step_done(tid, sid):
                continue
            self.s.renew(tid)
            try:
                res = await self._exec(tid, plan, st)
            except ToolMissing as e:
                res = {"skipped": str(e)}
            except Exception as e:
                if _retryable(e):
                    raise Retry(f"{st['op']}: {e}") from e
                if st["op"] in ("note", "label", "post"):
                    res = {"failed": f"{type(e).__name__}: {e}"[:300]}
                elif st["op"] in ("refund", "credit") and "__shipping__" in sid:
                    res = {"failed": str(e)[:300]}
                else:
                    raise
            self.s.mark_step(tid, sid, res)
            if st["op"] == "request_approval" and isinstance(res, str) and res:
                self.s.set_phase(tid, "pre", approval_id=res)
            self.trace("step", step=sid, op=st["op"], result=res)

    async def _exec(self, tid: str, plan: dict, st: dict) -> Any:
        op = st["op"]
        if "__shipping__" in st["id"]:  # shipping is refunded once per order, whichever ticket asks
            k = key(plan.get("order_id"), "__shipping__", st["op"])
        else:
            k = key(tid, plan.get("order_id"), st.get("line_id"), st["id"])
        target = plan.get("ticket_id") or tid
        if op == "note":
            return await self.w.note(target, st["text"], k)
        if op == "reply":
            return await self.w.reply(target, st["text"], k)
        if op == "set_status":
            return await self.w.set_status(target, st["status"], k)
        if op == "label":
            return await self.w.label(st["order_id"], st.get("line_id"), st["free"], k)
        if op == "exchange":
            return await self.w.exchange(st["order_id"], st["line_id"], st.get("sku"), k)
        if op == "request_approval":
            return await self.w.request_approval(st["amount"], st["reason"], st["channel"], st["subject"], k)
        if op in ("refund", "credit"):
            amount = await self._capped(st)
            if amount <= 0:
                return {"skipped": "nothing remaining to pay (R6)"}
            line = st["line_id"] if await self.w.refund_takes_line(op) else None
            fn = self.w.refund if op == "refund" else self.w.credit
            kwargs = {"customer": st.get("customer")} if op == "credit" else {}
            res = await fn(st["order_id"], line, amount, st["reason"], k, **kwargs)
            return {"amount": amount, "result": res}
        raise ValueError(f"unknown step op {op}")

    async def _capped(self, st: dict) -> int:
        """R6 guard: re-read the order just before paying and never exceed what remains."""
        amount = int(st["amount"])
        if st.get("line_id") is None:
            return amount
        try:
            order = await self.w.get_order(st["order_id"])
        except Exception as e:
            if _retryable(e):
                raise
            return amount
        line = order.line(st["line_id"])
        if line is None:
            if st["line_id"] == order.shipping_line_id:
                return min(amount, order.shipping_cents)
            return amount
        if amount > line.remaining_cents:
            self.trace("cap_applied", requested=amount, remaining=line.remaining_cents)
        return min(amount, line.remaining_cents)

    # ------------------------------------------------------------------ approvals -------------
    async def on_approval(self, payload: dict) -> dict:
        event_id, approval_id, decision = parse_approval_event(payload)
        if event_id:
            prior = self.s.event(event_id)
            if prior is not None:
                self.trace("duplicate_event", response=prior)
                return prior
        if not approval_id:
            return {"status": "rejected", "summary": "approval.decided without an approval id"}
        plan_row = self.s.plan_by_approval(approval_id)
        if plan_row is None:
            resp = {"status": "handled", "summary": f"no pending request for approval {approval_id}; nothing to do"}
            return self._event_done(event_id, resp)
        tid, plan = plan_row["ticket_id"], plan_row["plan"]
        async with self._lock(tid):
            if event_id and not self.s.claim_event(event_id):
                prior = self.s.event(event_id)
                return prior or {"status": "handled", "summary": "duplicate approval event; already processing"}
            try:
                resp = await self._apply_decision(tid, plan, approval_id, decision)
            except BaseException:
                if event_id:
                    self.s.unclaim_event(event_id)
                raise
            return self._event_done(event_id, resp)

    def on_settled(self, payload: dict) -> dict:
        """refund.settled: record it; the refund already happened, so nothing else to do."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        refund_id = data.get("refund_id")
        event_id = payload.get("webhook_id") or (f"settled:{refund_id}" if refund_id else None)
        if event_id and (prior := self.s.event(str(event_id))) is not None:
            return prior
        resp = {
            "status": "handled",
            "summary": f"refund {refund_id} on order {data.get('order_id')} settled "
            f"({data.get('amount')} cents); recorded",
        }
        self.trace("refund_settled", data=data)
        return self._event_done(str(event_id) if event_id else None, resp)

    def _event_done(self, event_id: str | None, resp: dict) -> dict:
        if event_id:
            self.s.claim_event(event_id)
            self.s.save_event(event_id, resp)
        return resp

    async def _apply_decision(self, tid: str, plan: dict, approval_id: str, decision: str | None) -> dict:
        if (self.s.plan(tid) or {}).get("phase") == "pre" and decision in ("approved", "rejected"):
            # the decision came before this ticket finished asking for it (its first phase was interrupted):
            # keep it and apply it the moment the ticket reaches awaiting_approval
            ek = f"early-approval:{approval_id}"
            if self.s.claim_event(ek):
                self.s.save_event(ek, {"decision": decision})
            self.trace("early_approval", approval_id=approval_id, decision=decision)
            return {
                "status": "deferred",
                "summary": f"approval {approval_id} {decision}; applied when ticket {tid} finishes its request",
            }
        if decision == "approved":
            if (
                self.s.transition(tid, "awaiting_approval", "executing_post")
                or (self.s.plan(tid) or {}).get("phase") == "executing_post"
            ):
                return await self._finish_post(tid, plan)
            row = self.s.ticket(tid)
            out = json.loads(row["outcome_json"] or "{}") if row else {}
            return {"status": "handled", "summary": f"approval {approval_id} already applied: {out.get('summary', '')}"}
        if decision == "rejected":
            phase = (self.s.plan(tid) or {}).get("phase")
            if not self.s.transition(tid, "awaiting_approval", "rejected") and phase != "rejected":
                return {"status": "handled", "summary": f"approval {approval_id} already settled"}
            steps = [
                {
                    "id": "note-rejected",
                    "op": "note",
                    "text": f"Approval {approval_id} was rejected; no money moved. Handing to a person.",
                },
                {"id": "reply-rejected", "op": "reply", "text": pol.rejected_reply(plan.get("action", "refund"))},
                {"id": "status-rejected", "op": "set_status", "status": "with_person"},
            ]
            await self._run_steps(tid, plan, steps)
            out = {"status": "handled", "summary": f"R10: approval rejected; no refund; ticket {tid} with_person"}
            self.s.finish_ticket(tid, "done", out, None, None)
            return out
        return {"status": "handled", "summary": f"approval {approval_id}: unreadable decision; no action"}

    # ------------------------------------------------------------------ schedules -------------
    async def on_schedule(self, kind: str) -> dict:
        n = await self.run_due_jobs()
        waiting = len(self.s.plans_in_phase("awaiting_approval"))
        stuck = self.s.plans_in_phase("executing_post")
        resumed = 0
        for p in stuck:
            async with self._lock(p["ticket_id"]):
                await self._finish_post(p["ticket_id"], p["plan"])
                resumed += 1
        return {
            "status": "handled",
            "summary": f"{kind}: retried {n} deferred job(s), resumed {resumed} approved plan(s), "
            f"{waiting} awaiting approval",
        }

    # ------------------------------------------------------------------ ticket updates --------
    async def on_ticket_update(self, d: dict, payload: dict) -> dict:
        """A customer follow-up. A ticket is decided again only while its latest decision is still waiting
        on the customer (identification or which item) and nothing was paid; every other follow-up goes to
        a person. Re-decisions are numbered ``tid#reopen1``, ``#reopen2``...; one per waiting decision, so a
        second follow-up can never decide (or pay) the same ticket twice."""
        tid = _ticket_id(payload)
        row = self.s.ticket(tid)
        if row is None:
            return await self.on_ticket({**d, "kind": "ticket.created"}, payload)
        async with self._lock(tid):
            n, latest_key = 0, tid
            while self.s.plan(f"{tid}#reopen{n + 1}") is not None:
                n += 1
                latest_key = f"{tid}#reopen{n}"
            latest = self.s.plan(latest_key) or {}
            latest_row = self.s.ticket(latest_key) or {}
            waiting = (
                latest.get("plan", {}).get("action") in ("ask_identification", "which_item")
                and latest_row.get("state") == "done"
            )
            if waiting:
                reopen = f"{tid}#reopen{n + 1}"
                claimed, _ = self.s.claim_ticket(reopen, self.version)
                if claimed:
                    ticket = await self._load_ticket(payload)
                    ticket.id = tid
                    try:
                        return await self._reopen(d, tid, reopen, ticket)
                    except BaseException:
                        self.s.release_ticket(reopen)
                        raise
        note = f"Customer follow-up received ({d.get('kind')}); handing to a person."
        await self.w.note(tid, note, key(tid, "followup", d.get("request_id")))
        await self.w.set_status(tid, "with_person", key(tid, "status", "with_person", d.get("request_id")))
        return {"status": "handled", "summary": f"follow-up on ticket {tid} handed to a person"}

    async def _reopen(self, d: dict, tid: str, plan_key: str, ticket: Ticket) -> dict:
        ex = await self._extract(ticket.text)
        anchor = ticket.created_at or d.get("virtual_now")
        rs = pol.select_rule_set(self.policy, anchor)
        params = rs["params"]

        def finish(plan: dict) -> dict:
            plan["ticket_id"] = tid  # world calls target the real ticket; steps are recorded under plan_key
            return plan

        # the same hand-off checks as a new ticket: safety and legal, readers disagreeing, then the order's
        early = pol.hand_to_person_reasons(ex, None, None, params)
        if early:
            plan = finish(self._plan_person(tid, None, rs["id"], early, ex, []))
        elif ex.unclear:
            plan = finish(
                self._plan_simple(
                    tid,
                    None,
                    rs["id"],
                    "hand_to_person",
                    [],
                    "with_person",
                    reply=None,
                    note=f"Handed to a person: {ex.unclear}.",
                    extra_notes=[],
                )
            )
        else:
            order, why = await self._identify(ticket, ex)
            if order is None:
                plan = finish(
                    self._plan_simple(
                        tid,
                        None,
                        rs["id"],
                        "ask_identification",
                        ["R9"],
                        "waiting_on_customer",
                        reply=None,
                        note=f"Follow-up still lacks identification ({why}).",
                        extra_notes=[],
                    )
                )
            else:
                returns = None
                who = _returning_customer(order, ticket)
                if who:
                    try:
                        returns = await self.w.customer_returns(who, 90)
                    except Exception as e:
                        if _retryable(e):
                            raise Retry(f"helpdesk returns lookup unavailable: {e}") from e
                reasons = pol.hand_to_person_reasons(ex, order, returns, params)
                items = match_items(order, ticket.text)
                if reasons or not items:
                    plan = finish(
                        self._plan_person(tid, order.id, rs["id"], reasons or ["could not tell which item"], ex, [])
                    )
                else:
                    day = pol.parse_day(anchor) or pol.parse_day(d.get("virtual_now"))
                    dec = pol.decide(order, items, ex, params, day)
                    if dec.action == "replacement":
                        ok = await self._once(
                            plan_key,
                            "replacement",
                            lambda: self.w.replacement(
                                order.id, items[0].line.id, key(tid, order.id, items[0].line.id, "replacement")
                            ),
                        )
                        if not ok:
                            dec = pol.decide(order, items, ex, params, day, replacement_unavailable=True)
                    plan = finish(self._plan_from_decision(tid, order, items, dec, rs["id"], params, [], ticket))
        self.s.save_plan(plan_key, plan.get("order_id"), plan, "pre", self.version)
        stored = self.s.plan(plan_key)
        return await self._run_plan(plan_key, stored["plan"], stored["phase"])


# ---------------------------------------------------------------- helpers ----------------------
def _ticket_id(payload: dict) -> str | None:
    if not isinstance(payload, dict):
        return None
    t = payload.get("ticket")
    if isinstance(t, dict):
        v = t.get("id") or t.get("ticket_id")
        if v:
            return str(v)
    elif isinstance(t, str | int) and t:
        return str(t)
    for k in ("ticket_id", "ticketId"):
        if payload.get(k):
            return str(payload[k])
    return None


def _retryable(e: BaseException) -> bool:
    if isinstance(e, Retry):
        return True
    if getattr(e, "retryable", False):
        return True
    import httpx

    return isinstance(e, httpx.TransportError | asyncio.TimeoutError)


KEEP_RE = re.compile(r"\b(keep|keeping|kept|hold(ing)? on to|holding onto|not (returning|sending( back)?))\b", re.I)
RETURN_RE = re.compile(r"\b(return\w*|send(ing)? (back|it|them)|sending|refund\w*|exchang\w*)\b", re.I)


def _kept_words(text: str) -> set[str]:
    """Words the customer says they keep: from "keeping" to the end of the clause or the next return verb.
    "Returning the pot and keeping the stove and mug" keeps {stove, mug}; "Keeping the pot, returning the
    pan" keeps {pot}."""
    out: set[str] = set()
    for clause in re.split(r"[.;!?,]|\bbut\b", text, flags=re.I):
        for m in KEEP_RE.finditer(clause):
            rest = clause[m.end() :]
            stop = RETURN_RE.search(rest)
            out |= _words(rest[: stop.start()] if stop else rest)
    return out


def _returning_customer(order, ticket) -> str | None:
    """Who is returning the item. For a gift that is the recipient who wrote in, not the buyer (R8)."""
    if getattr(order, "gift", False):
        return ticket.customer_id or ticket.customer_email or order.customer_id or order.email
    return order.customer_id or ticket.customer_id or order.email or ticket.customer_email


def _words(s: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z][a-z'-]+", s.lower()):
        if w in STOP or len(w) < 3:
            continue
        out.add(w)
        if w.endswith("es") and len(w) > 4:
            out.add(w[:-2])
        if w.endswith("s") and len(w) > 3:
            out.add(w[:-1])
    return out


def match_items(order: Order, text: str, *, strict: bool = False) -> list[ReturnItem]:
    """Which lines (and kit parts) the customer is returning, from the words they used."""
    tw = _words(text or "")
    kept = _kept_words(text or "")
    scored = []
    for ln in order.lines:
        part_hits = [p for p in ln.kit_parts if _words(p.name) & tw and not _words(p.name) <= kept]
        name_words = _words(ln.name) & tw
        name_hit = 0 if name_words and name_words <= kept else len(name_words)
        scored.append((ln, name_hit, part_hits))
    hits = [(ln, n, parts) for ln, n, parts in scored if n or parts]
    if not hits:
        if len(order.lines) == 1 and not strict:
            return [ReturnItem(order.lines[0])]
        return []
    best = max(n + len(parts) for _, n, parts in hits)
    out: list[ReturnItem] = []
    for ln, n, parts in hits:
        if n + len(parts) < best and len(hits) > 1:
            continue
        # kit: a part is returned alone when the text names it and not every part of the kit
        if parts and len({p.name for p in parts}) < len(ln.kit_parts):
            out += [ReturnItem(ln, p) for p in parts]
        else:
            out.append(ReturnItem(ln))
    return out
