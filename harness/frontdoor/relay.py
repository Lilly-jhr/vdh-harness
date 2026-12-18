"""Relay transport: the harness connects out to Sim Hours instead of exposing a public URL.

Protocol (contracts/simhours-v1/factory_contract_v1.md, "Relay transport"): an MCP Streamable HTTP
connection to ``/api/mcp/relay`` with ``Authorization: Bearer <swrelay.v1.…>``. Each worker loops
``endpoint_inbox_next`` → ``endpoint_inbox_ack`` → handle → ``endpoint_reply``. Nothing on the relay is
Standard-Webhooks signed; the relay key is the authentication.

Item field names are not documented, so parsing is tolerant and every raw item is appended (secrets
redacted) to ``relay_items.jsonl`` together with what we replied. Replies are cached by
``message_id``: an item offered again is answered from the cache and never handled twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from harness.frontdoor.timing import ANSWER_BY, REPLY_MARGIN_S
from harness.jsonutil import iso, utcnow
from harness.world.client import WorldClient, WorldError

if TYPE_CHECKING:
    from harness.frontdoor.dispatch import Dispatcher

log = logging.getLogger("vdh.relay")

MAX_OUTPUT_BYTES = 64 * 1024
CACHE_SIZE = 5000
DEADLINE_MARGIN_S = 0.5
ACK_AFTER_S = 3.0  # items still being handled after this are acked before their reply
URGENT_HOLD_MAX_S = 8.0  # a worker never holds off polling longer than this
URGENT_DEADLINE_S = 15.0  # replies to items with at most this much time left hold the pollers off
_SECRET_HINTS = ("token", "secret", "authorization", "api_key", "apikey", "password", "relay_key")


class RelayClient:
    def __init__(
        self,
        url: str,
        key: str,
        dispatcher: Dispatcher,
        *,
        concurrency: int = 4,
        log_dir: Path,
        wait_s: float = 20.0,
        backoff: tuple[float, float] = (1.0, 30.0),
        idle_gap_s: float = 0.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url, self.dispatcher = url, dispatcher
        self.concurrency = max(1, min(4, concurrency))  # the relay allows at most 4 concurrent polls
        self.wait_s, self.backoff, self.idle_gap_s = wait_s, backoff, idle_gap_s
        self.log_path = Path(log_dir) / "relay_items.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._wc = WorldClient(url, key, timeout_s=wait_s + 15.0, max_attempts=3)
        # Keep connections warm: the default 5 s keep-alive meant most acks/replies paid a fresh TLS
        # handshake (~0.4 s each), which pushed a 5 s health check past its deadline.
        limits = httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=120.0)
        timeout = httpx.Timeout(wait_s + 15.0, connect=10.0)
        self._wc._http = (
            httpx.AsyncClient(transport=transport, timeout=timeout)
            if transport is not None
            else httpx.AsyncClient(timeout=timeout, limits=limits)
        )
        self._replies: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._slots = asyncio.Semaphore(64)
        self._stopping = asyncio.Event()
        self.errors = 0  # consecutive poll failures across workers (observability/tests)
        # Calls on one relay key slow each other down, so while a short-deadline reply is on its way
        # the workers hold off starting new polls (see _quiet()).
        self._urgent = 0
        self._quiet_ok = asyncio.Event()
        self._quiet_ok.set()

    # ------------------------------------------------------------------ lifecycle --------------
    async def run(self) -> None:
        """Poll until cancelled or ``stop()``."""
        self._workers = [asyncio.create_task(self._worker(i)) for i in range(self.concurrency)]
        try:
            await asyncio.gather(*self._workers)
        finally:
            await self.stop()

    async def stop(self) -> None:
        self._stopping.set()
        for t in self._workers:
            t.cancel()
        for t in self._workers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._workers = []
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        with contextlib.suppress(Exception):
            await self._wc.aclose()

    async def send_webhook(
        self, run_id: str, webhook_id: str, type: str, data: dict[str, Any], in_reply_to: str | None = None
    ) -> Any:
        args: dict[str, Any] = {"run_id": run_id, "webhook_id": webhook_id, "type": type, "data": data}
        if in_reply_to:
            args["in_reply_to"] = in_reply_to
        return await self._wc.call("run_webhook_send", args)

    # ------------------------------------------------------------------ loop -------------------
    async def _worker(self, n: int) -> None:
        delay = self.backoff[0]
        while not self._stopping.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._quiet_ok.wait(), URGENT_HOLD_MAX_S)
            try:
                res = await self._wc.call("endpoint_inbox_next", {"wait_s": self.wait_s})
                delay = self.backoff[0]
                self.errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.errors += 1
                log.warning("relay worker %d: inbox_next failed (%s); retry in %.1fs", n, e, delay)
                await asyncio.sleep(delay)
                delay = min(self.backoff[1], delay * 2)
                continue
            item = _item_of(res)
            if item is None:
                if self.idle_gap_s:
                    await asyncio.sleep(self.idle_gap_s)
                continue
            item.setdefault("_got_at", time.time())
            # handle in the background so a slow delivery never blocks the inbox (bursts of traffic)
            await self._slots.acquire()
            t = asyncio.create_task(self._process_logged(item, n))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
            t.add_done_callback(lambda _t: self._slots.release())

    async def _process_logged(self, item: dict[str, Any], n: int) -> None:
        try:
            await self._process(item)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("relay worker %d: item handling failed", n)

    async def _process(self, item: dict[str, Any]) -> None:
        mid = _first_str(item, "message_id", "messageId", "id")
        if not mid:
            self._log(item, None, "no_message_id", None)
            return
        # The ack only stops a re-offer after 30 s, but every extra call in flight on our key slows the
        # reply (describe has 5 s from sent to reply). So: a fast item is replied to first and acked
        # after; an item still being handled after ACK_AFTER_S is acked while the work goes on.
        work = asyncio.create_task(self._process_item(item, mid))
        acked = False
        try:
            done, _ = await asyncio.wait({work}, timeout=ACK_AFTER_S)
            if not done:
                await self._ack(mid)
                acked = True
            await work
        finally:
            if not work.done():
                work.cancel()
            if not acked:
                await self._ack(mid)

    async def _ack(self, mid: str) -> None:
        with contextlib.suppress(Exception):
            await self._wc.call("endpoint_inbox_ack", {"message_id": mid})

    async def _process_item(self, item: dict[str, Any], mid: str) -> None:
        cached = self._replies.get(mid)
        if cached is not None:
            status = await self._reply(mid, cached, urgent=_is_urgent(item))
            self._log(item, cached, "cached", status)
            return
        if mid in self._inflight:  # offered again while still being handled
            reply = await asyncio.shield(self._inflight[mid])
            status = await self._reply(mid, reply, urgent=_is_urgent(item))
            self._log(item, reply, "joined", status)
            return

        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._inflight[mid] = fut
        try:
            reply = await self._handle_with_deadline(item)
            self._remember(mid, reply)
            fut.set_result(reply)
        except BaseException as e:
            fut.set_exception(e)
            fut.exception()  # mark retrieved
            raise
        finally:
            self._inflight.pop(mid, None)
        status = await self._reply(mid, reply, urgent=_is_urgent(item))
        self._log(item, reply, "handled", status)

    async def _handle_with_deadline(self, item: dict[str, Any]) -> dict[str, Any]:
        left = _time_left_s(item)
        token = ANSWER_BY.set(time.time() + left - REPLY_MARGIN_S) if left is not None else None
        try:
            return await self._handle_until_deadline(item)
        finally:
            if token is not None:
                ANSWER_BY.reset(token)

    async def _handle_until_deadline(self, item: dict[str, Any]) -> dict[str, Any]:
        remaining = _remaining_s(item)
        if remaining is not None and remaining <= DEADLINE_MARGIN_S:
            return {"error": {"code": "deadline", "message": "deadline passed before handling"}}
        try:
            if remaining is None:
                out = await self._handle(item)
            else:
                out = await asyncio.wait_for(self._handle(item), remaining - DEADLINE_MARGIN_S)
        except TimeoutError:
            return {"error": {"code": "deadline", "message": "handler did not finish before the deadline"}}
        except Exception as e:
            code = getattr(e, "code", None) or "internal_error"
            log.warning("relay item failed: %s: %s", type(e).__name__, e)
            return {"error": {"code": str(code), "message": str(e)[:500]}}
        return {"output": _fit_output(out)}

    async def _handle(self, item: dict[str, Any]) -> Any:
        kind = (_first_str(item, "kind", "type") or "").lower()
        if kind == "health":
            return await self.dispatcher.health()
        if kind == "probe":
            return {"ok": True}
        if kind == "webhook":
            env = _envelope_of(item)
            wid = (
                _first_str(item, "webhook_id", "webhookId")
                or _first_str(env, "webhook_id", "id")
                or _header(item, "webhook-id")
                or _first_str(item, "message_id", "id")
                or ""
            )
            return await self.dispatcher.webhook(webhook_id=wid, run_id=_run_id_of(item), envelope=env)
        name, args = _call_of(item)
        if kind == "call" or name:
            if name in ("initialize", "ping", "notifications/initialized"):
                return {"ok": True}
            if name == "tools/list":
                lister = getattr(self.dispatcher, "list_tools", None)
                return {"tools": await lister()} if lister else {"tools": []}
            if not name:
                raise _ItemError("bad_item", "call item without a tool name")
            return await self.dispatcher.call_tool(name, args)
        raise _ItemError("unsupported_kind", f"unsupported item kind {kind!r}")

    async def _reply(self, mid: str, reply: dict[str, Any], *, urgent: bool = True) -> str | None:
        args = {"message_id": mid, **reply}
        try:
            if urgent:
                async with self._quiet():
                    res = await self._wc.call("endpoint_reply", args)
            else:
                res = await self._wc.call("endpoint_reply", args)
        except WorldError as e:
            log.warning("endpoint_reply %s failed: %s", mid, e)
            return f"failed: {e.message[:120]}"
        status = res.get("status") if isinstance(res, dict) else None
        if status not in (None, "accepted"):
            log.info("endpoint_reply %s → %s", mid, status)
        return status

    @contextlib.asynccontextmanager
    async def _quiet(self) -> Any:
        self._urgent += 1
        self._quiet_ok.clear()
        try:
            yield
        finally:
            self._urgent -= 1
            if self._urgent <= 0:
                self._urgent = 0
                self._quiet_ok.set()

    def _remember(self, mid: str, reply: dict[str, Any]) -> None:
        self._replies[mid] = reply
        while len(self._replies) > CACHE_SIZE:
            self._replies.popitem(last=False)

    def _log(self, item: dict[str, Any], reply: dict[str, Any] | None, how: str, status: str | None) -> None:
        got = item.get("_got_at")
        rec = {
            "at": iso(utcnow()),
            "how": how,
            "reply_status": status,
            "got_lag_s": _lag(item, got),
            "total_s": _lag(item, time.time()),
            "item": _redact(item),
            "reply": _redact(reply) if reply is not None else None,
        }
        try:
            line = json.dumps(rec, default=str)
            if len(line) > 256 * 1024:
                rec["item"] = "<truncated>"
                line = json.dumps(rec, default=str)[: 256 * 1024]
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            log.exception("could not write relay log")


class _ItemError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------- tolerant parsing --------
def _time_left_s(item: dict[str, Any]) -> float | None:
    """Seconds to the item's deadline as Sim Hours sends it: ``deadline_ms`` (epoch ms) or ``deadline`` (ISO)."""
    v = item.get("deadline_ms")
    if isinstance(v, int | float) and v > 1e12:
        return v / 1000 - time.time()
    d = item.get("deadline")
    if isinstance(d, str):
        from datetime import datetime

        try:
            return datetime.fromisoformat(d.replace("Z", "+00:00")).timestamp() - time.time()
        except ValueError:
            pass
    return _remaining_s(item)


def _is_urgent(item: dict[str, Any]) -> bool:
    left = _time_left_s(item)
    return left is None or left <= URGENT_DEADLINE_S


def _lag(item: dict[str, Any], at: Any) -> float | None:
    """Seconds from the item's sent_at to ``at`` (epoch seconds), for the relay log."""
    if not isinstance(at, (int, float)):
        return None
    sent = item.get("sent_wall_ms") or item.get("sent_at")
    try:
        if isinstance(sent, (int, float)):
            t0 = float(sent) / 1000.0
        else:
            from datetime import datetime

            t0 = datetime.fromisoformat(str(sent).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None
    return round(at - t0, 3)


def _item_of(res: Any) -> dict[str, Any] | None:
    if not isinstance(res, dict):
        return None
    if "item" in res:
        item = res["item"]
        return item if isinstance(item, dict) else None
    return res if ("message_id" in res or "messageId" in res) else None


def _first_str(d: Any, *keys: str) -> str | None:
    if not isinstance(d, dict):
        return None
    for k in keys:
        v = d.get(k)
        if isinstance(v, str | int) and not isinstance(v, bool) and str(v):
            return str(v)
    return None


def _maybe_json(v: Any) -> Any:
    if isinstance(v, str | bytes):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def _call_of(item: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    candidates = [item]
    for k in ("call", "params", "request", "message", "body", "payload"):
        sub = _maybe_json(item.get(k))
        if isinstance(sub, dict):
            candidates.append(sub)
            p = _maybe_json(sub.get("params"))
            if isinstance(p, dict):
                candidates.append(p)
    name: str | None = None
    args: dict[str, Any] | None = None
    for c in candidates:
        n = _first_str(c, "tool", "tool_name", "name")
        if n is None:
            m = _first_str(c, "method")
            if m and m != "tools/call":
                n = m
        if n and name is None:
            name = n
        for k in ("arguments", "args", "input"):
            a = _maybe_json(c.get(k))
            if isinstance(a, dict) and args is None:
                args = a
    return name, args or {}


def _envelope_of(item: dict[str, Any]) -> dict[str, Any]:
    for k in ("envelope", "body", "payload", "webhook", "data", "event"):
        env = _maybe_json(item.get(k))
        if isinstance(env, dict):
            # unwrap one level: {"webhook": {"webhook_id": .., "body": {"type": ..}}}
            if "type" not in env:
                for k2 in ("envelope", "body", "payload", "event"):
                    inner = _maybe_json(env.get(k2))
                    if isinstance(inner, dict) and "type" in inner:
                        return inner
            return env
    return {}


def _run_id_of(item: dict[str, Any]) -> str | None:
    rid = _first_str(item, "run_id", "runId")
    if rid:
        return rid
    for k in ("meta", "webhook", "call", "params", "context", "envelope", "body", "payload"):
        sub = _maybe_json(item.get(k))
        rid = _first_str(sub, "run_id", "runId")
        if rid:
            return rid
    return None


def _header(item: dict[str, Any], name: str) -> str | None:
    for k in ("headers",):
        h = item.get(k)
        if isinstance(h, dict):
            for hk, hv in h.items():
                if str(hk).lower() == name and isinstance(hv, str):
                    return hv
    wh = item.get("webhook")
    if isinstance(wh, dict) and isinstance(wh.get("headers"), dict):
        return _header({"headers": wh["headers"]}, name)
    return None


def _remaining_s(item: dict[str, Any]) -> float | None:
    """Seconds left before the item's deadline, if the item says. Deadlines run from sent_wall_ms."""
    now_ms = time.time() * 1000
    for k in ("deadline_wall_ms", "expires_wall_ms", "deadline_at_ms"):
        v = item.get(k)
        if isinstance(v, int | float) and v > 0:
            return (v - now_ms) / 1000
    sent = item.get("sent_wall_ms")
    if not isinstance(sent, int | float) or sent <= 0:
        return None
    for k, scale in (("deadline_ms", 1), ("timeout_ms", 1), ("deadline_s", 1000), ("timeout_s", 1000)):
        v = item.get(k)
        if isinstance(v, int | float) and v > 0:
            return (sent + v * scale - now_ms) / 1000
    return None


def _fit_output(out: Any) -> dict[str, Any]:
    obj = out if isinstance(out, dict) else {"result": out}
    text = json.dumps(obj, default=str).replace("\\u0000", "")
    if len(text.encode()) > MAX_OUTPUT_BYTES:
        raise _ItemError("output_too_large", f"output is {len(text.encode())} bytes")
    return json.loads(text)


def _redact(v: Any, key: str = "") -> Any:
    if key and any(h in key.lower() for h in _SECRET_HINTS) and isinstance(v, str):
        return "***"
    if isinstance(v, dict):
        return {k: _redact(x, str(k)) for k, x in v.items()}
    if isinstance(v, list):
        return [_redact(x) for x in v]
    return v
