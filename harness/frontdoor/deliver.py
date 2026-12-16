"""The traffic channel: ``deliver`` (PLAN.md D2).

Guarantees:
* **Same request_id → the first result, with no new effect.** The record is kept at the front door
  and does not depend on version, so a duplicate after a blue-green switch still returns v1's
  answer. Concurrent duplicates share one in-flight future.
* **Answered within the deadline.** The app gets ``deadline − safety``, counted from arrival, or less
  when the relay says the caller's own deadline comes sooner (:mod:`harness.frontdoor.timing`). On timeout, connection
  failure or a bad reply, the answer is ``deferred`` and the request is queued for **re-drive** to
  the live version with the same request_id. The app dedupes it in turn, and the delivery record gets
  ``completed_by_version``.
* **Attribution.** ``served_by_version`` is the version that answered or accepted the request. It
  comes from the route snapshot taken at arrival.
* A product with no live version yet: ``deferred`` plus re-drive once a route exists.
* Change-over hold (PLAN.md D7) plugs in via ``hold``. It is not used in Phase 1.

Every final answer is appended to ``$WORKDIR/deliveries/<sim_run_id>.jsonl``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from harness.contract.models import DeliverIn
from harness.deploy.router import Route, Router
from harness.frontdoor.timing import answer_by_monotonic
from harness.jsonutil import iso, utcnow
from harness.store import Store, dumps

log = logging.getLogger("vdh.deliver")

SAFETY_S = 8.0
REDRIVE_MAX_ATTEMPTS = 30


def _answer_deadline(t0: float, deadline_s: float) -> float:
    """Monotonic time to stop waiting for the app: our own budget, or the caller's if it is sooner."""
    own = t0 + deadline_s - SAFETY_S
    caller = answer_by_monotonic()
    return own if caller is None else min(own, caller)


def _resp(request_id: str, status: str, version: str | None, summary: str) -> dict[str, Any]:
    return {"request_id": request_id, "status": status, "served_by_version": version, "summary": summary}


class DeliverService:
    def __init__(
        self,
        store: Store,
        router: Router,
        workdir: Path,
        *,
        default_deadline_s: float = 60.0,
        http: httpx.AsyncClient | None = None,
        hold: Callable[[str, DeliverIn], Awaitable[bool]] | None = None,
    ):
        self.store, self.router, self.workdir = store, router, Path(workdir)
        self.default_deadline_s = default_deadline_s
        self.http = http or httpx.AsyncClient(limits=httpx.Limits(max_connections=128))
        self.hold = hold
        self._inflight: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._sem: dict[str, asyncio.Semaphore] = {}
        (self.workdir / "deliveries").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ public -----------------
    async def deliver(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        received_at = utcnow()
        try:
            d = DeliverIn.model_validate(args)
        except ValidationError as e:
            rid = str(args.get("request_id") or "")
            field = ".".join(str(x) for x in e.errors()[0]["loc"]) or "payload"
            return _resp(rid, "rejected", None, f"invalid delivery: {field}")

        prior = await self._get(d.request_id)
        if prior is not None and prior["state"] == "final":
            await self._bump_duplicate(d.request_id)
            log.info("duplicate request_id %s → first result", d.request_id)
            return json.loads(prior["response_json"])
        if d.request_id in self._inflight:
            await self._bump_duplicate(d.request_id)
            return await self._await_existing(d, t0)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._inflight[d.request_id] = fut
        try:
            product = await self._product(d.product_id)
            deadline_s = float(product["deadline_s"]) if product else self.default_deadline_s
            if prior is None:
                await self._insert(d, received_at, product)
            if product is None:
                resp = _resp(d.request_id, "rejected", None, f"unknown product_id {d.product_id!r}")
            else:
                resp = await self._process(d, _answer_deadline(t0, deadline_s))
            await self._finalise(d, resp, received_at, t0, product)
            fut.set_result(resp)
            return resp
        except BaseException as e:  # never leave waiters hanging
            if not fut.done():
                fut.set_exception(e)
            raise
        finally:
            self._inflight.pop(d.request_id, None)
            if fut.done() and not fut.cancelled():
                fut.exception()  # mark retrieved

    # ------------------------------------------------------------------ internals --------------
    async def _await_existing(self, d: DeliverIn, t0: float) -> dict[str, Any]:
        fut = self._inflight[d.request_id]
        product = await self._product(d.product_id)
        deadline_s = float(product["deadline_s"]) if product else self.default_deadline_s
        try:
            wait = max(0.1, _answer_deadline(t0, deadline_s) - time.monotonic())
            return await asyncio.wait_for(asyncio.shield(fut), wait)
        except TimeoutError:
            route = self.router.snapshot(d.product_id)
            return _resp(d.request_id, "deferred", route.version if route else None, "accepted; still processing")

    async def _process(self, d: DeliverIn, deadline: float) -> dict[str, Any]:
        route = self.router.snapshot(d.product_id)  # taken once, at arrival
        if route is None:
            await self._enqueue_redrive(d.request_id, d.product_id, "product not live yet")
            return _resp(d.request_id, "deferred", None, "accepted; product not live yet, queued")
        if self.hold is not None and await self.hold(d.product_id, d):
            await self._enqueue_redrive(d.request_id, d.product_id, "change-over hold")
            return _resp(
                d.request_id, "deferred", route.version, "accepted during change-over; completes on new policy"
            )
        sem = self._sem.setdefault(d.product_id, asyncio.Semaphore(32))
        try:
            async with asyncio.timeout(max(0.1, deadline - time.monotonic())):
                async with sem:
                    return await self._call_app(route, d)
        except (TimeoutError, httpx.HTTPError, AppReplyError) as e:
            log.warning("deliver %s on %s failed (%s); deferring + re-drive", d.request_id, route.version, e)
            await self._enqueue_redrive(d.request_id, d.product_id, f"{type(e).__name__}: {e}"[:200])
            return _resp(d.request_id, "deferred", route.version, "accepted; processing continues")

    async def _call_app(self, route: Route, d: DeliverIn) -> dict[str, Any]:
        async with self.router.serving(route):
            r = await self.http.post(
                f"http://127.0.0.1:{route.port}/deliver", json=d.model_dump(mode="json"), timeout=None
            )
        if r.status_code != 200:
            raise AppReplyError(f"app HTTP {r.status_code}")
        try:
            body = r.json()
            status = body["status"]
        except (ValueError, KeyError) as e:
            raise AppReplyError("malformed app reply") from e
        if status not in ("handled", "deferred", "rejected"):
            raise AppReplyError(f"app returned unknown status {status!r}")
        return _resp(d.request_id, status, route.version, str(body.get("summary", ""))[:2000])

    # ------------------------------------------------------------------ re-drive ---------------
    async def _enqueue_redrive(self, request_id: str, product_id: str, reason: str) -> None:
        def _w(db):
            db.execute(
                "INSERT INTO redrive(request_id, product_id, reason, next_at) VALUES(?,?,?,?) "
                "ON CONFLICT(request_id) DO NOTHING",
                (request_id, product_id, reason, time.time() + 1.0),
            )

        await self.store.call(_w)

    async def redrive_loop(self, interval_s: float = 1.0) -> None:
        """Re-send deferred deliveries to the live version until handled (runs until cancelled)."""
        while True:
            await asyncio.sleep(interval_s)
            with contextlib.suppress(Exception):
                await self.redrive_once()

    async def redrive_once(self) -> int:
        due = await self.store.call(
            lambda db: [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM redrive WHERE next_at <= ? ORDER BY next_at LIMIT 50", (time.time(),)
                )
            ]
        )
        done = 0
        for item in due:
            if self.hold is not None:
                req = await self._get(item["request_id"])
                d = DeliverIn.model_validate(json.loads(req["request_json"]))
                if await self.hold(item["product_id"], d):
                    continue
            done += await self._redrive_item(item)
        return done

    async def _redrive_item(self, item: dict[str, Any]) -> int:
        rid = item["request_id"]
        route = self.router.snapshot(item["product_id"])
        req = await self._get(rid)
        if req is None:
            await self.store.call(lambda db: db.execute("DELETE FROM redrive WHERE request_id=?", (rid,)))
            return 0
        if route is not None:
            try:
                d = DeliverIn.model_validate(json.loads(req["request_json"]))
                async with asyncio.timeout(120):
                    res = await self._call_app(route, d)

                def _ok(db):
                    db.execute("DELETE FROM redrive WHERE request_id=?", (rid,))
                    db.execute(
                        "UPDATE deliveries SET completed_by_version=?, attempts=attempts+1 WHERE request_id=?",
                        (route.version, rid),
                    )

                await self.store.call(_ok)
                self._log_line(
                    {
                        "event": "redrive_completed",
                        "request_id": rid,
                        "completed_by_version": route.version,
                        "status": res["status"],
                        "summary": res["summary"],
                        "at": iso(utcnow()),
                    },
                    req.get("sim_run_id"),
                )
                return 1
            except (TimeoutError, httpx.HTTPError, AppReplyError, ValidationError) as e:
                err = f"{type(e).__name__}: {e}"[:200]
        else:
            err = "no live version"
        attempts = item["attempts"] + 1
        if attempts >= REDRIVE_MAX_ATTEMPTS:
            log.error("re-drive of %s abandoned after %d attempts: %s", rid, attempts, err)
            self._log_line(
                {"event": "redrive_abandoned", "request_id": rid, "error": err, "at": iso(utcnow())},
                req.get("sim_run_id"),
            )
            await self.store.call(lambda db: db.execute("DELETE FROM redrive WHERE request_id=?", (rid,)))
            return 0
        backoff = min(30.0, 0.5 * 2 ** min(attempts, 6))
        await self.store.call(
            lambda db: db.execute(
                "UPDATE redrive SET attempts=?, next_at=?, last_error=? WHERE request_id=?",
                (attempts, time.time() + backoff, err, rid),
            )
        )
        return 0

    # ------------------------------------------------------------------ persistence ------------
    async def _get(self, request_id: str) -> dict[str, Any] | None:
        return await self.store.call(
            lambda db: Store.row(db.execute("SELECT * FROM deliveries WHERE request_id=?", (request_id,)).fetchone())
        )

    async def _product(self, product_id: str) -> dict[str, Any] | None:
        return await self.store.call(
            lambda db: Store.row(db.execute("SELECT * FROM products WHERE product_id=?", (product_id,)).fetchone())
        )

    async def _insert(self, d: DeliverIn, received_at, product) -> None:
        payload_sha = hashlib.sha256(dumps(d.payload).encode()).hexdigest()

        def _w(db):
            db.execute(
                "INSERT OR IGNORE INTO deliveries(request_id, product_id, kind, virtual_now, payload_sha256, "
                "received_at, state, sim_run_id, request_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    d.request_id,
                    d.product_id,
                    d.kind,
                    iso(d.virtual_now),
                    payload_sha,
                    iso(received_at),
                    "inflight",
                    product["sim_run_id"] if product else None,
                    d.model_dump_json(),
                ),
            )

        await self.store.call(_w)

    async def _finalise(self, d: DeliverIn, resp, received_at, t0, product) -> None:
        answered = utcnow()
        latency = int((time.monotonic() - t0) * 1000)

        def _w(db):
            db.execute(
                "UPDATE deliveries SET state='final', status=?, served_by_version=?, summary=?, response_json=?, "
                "answered_at=?, latency_ms=?, attempts=attempts+1 WHERE request_id=?",
                (
                    resp["status"],
                    resp["served_by_version"],
                    resp["summary"],
                    dumps(resp),
                    iso(answered),
                    latency,
                    d.request_id,
                ),
            )

        await self.store.call(_w)
        self._log_line(
            {
                "event": "answered",
                "request_id": d.request_id,
                "product_id": d.product_id,
                "kind": d.kind,
                "virtual_now": iso(d.virtual_now),
                "received_at": iso(received_at),
                "answered_at": iso(answered),
                "latency_ms": latency,
                "status": resp["status"],
                "served_by_version": resp["served_by_version"],
                "summary": resp["summary"],
            },
            product["sim_run_id"] if product else None,
        )

    async def _bump_duplicate(self, request_id: str) -> None:
        await self.store.call(
            lambda db: db.execute("UPDATE deliveries SET duplicates=duplicates+1 WHERE request_id=?", (request_id,))
        )

    def _log_line(self, rec: dict[str, Any], sim_run_id: str | None) -> None:
        path = self.workdir / "deliveries" / f"{sim_run_id or 'unattributed'}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


class AppReplyError(RuntimeError):
    pass
