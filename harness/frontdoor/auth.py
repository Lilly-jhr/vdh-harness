"""Front-door authentication: Standard Webhooks (PLAN.md D2; tutor clarification).

Every call from Sim Hours carries:

    webhook-id: <message id>
    webhook-timestamp: <unix seconds>
    webhook-signature: v1,<base64 HMAC-SHA256(key, "<id>.<timestamp>.<raw body>")> [v1,<sig> ...]

where ``key`` is the base64-decoded part after ``whsec_`` of the registration secret. There is no
bearer token; the signature is the authentication.

Rules:
* Reject a timestamp more than ``tolerance_s`` (300 s) from our clock.
* A repeated ``webhook-id`` is a Sim Hours retry (same id, new timestamp and signature): it is never
  acted on twice. If the first response is stored it is returned as is; if the first attempt is still
  running, the retry passes through to the tool, whose own idempotency (order_id / request_id) returns
  the first result. Ids and responses are kept in SQLite for 15 min and survive restarts. An id is
  recorded only *after* its signature verifies, so forged requests cannot poison the store.

Business-level duplicates (same ``request_id`` / ``event_id`` under a new webhook id) are not
handled here. The deliver path and the app handle those.

Verification is implemented here (constant-time compare). ``tests/frontdoor/test_auth.py``
cross-checks it in both directions against the reference ``standardwebhooks`` library.
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from harness.jsonutil import iso, utcnow
from harness.store import Store

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

MAX_BODY = 1 << 20
REPLAY_TTL_S = 15 * 60

# The verified raw request body, visible to tool handlers (raw payload persistence, PLAN.md D2).
raw_body_var: contextvars.ContextVar[bytes | None] = contextvars.ContextVar("vdh_raw_body", default=None)


def sign(key: bytes, msg_id: str, ts: int, body: bytes) -> str:
    mac = hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


class AuthError(Exception):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def verify(key: bytes, headers: dict[str, str], body: bytes, *, now: float, tolerance_s: int) -> tuple[str, int]:
    """Return ``(webhook_id, timestamp)`` or raise ``AuthError``. Pure; no replay handling."""
    msg_id = headers.get("webhook-id", "")
    ts_raw = headers.get("webhook-timestamp", "")
    sig_hdr = headers.get("webhook-signature", "")
    if not (msg_id and ts_raw and sig_hdr):
        raise AuthError(401, "missing_signature_headers")
    if len(msg_id) > 256:
        raise AuthError(401, "bad_webhook_id")
    try:
        ts = int(ts_raw)
    except ValueError as e:
        raise AuthError(401, "bad_timestamp") from e
    if abs(now - ts) > tolerance_s:
        raise AuthError(401, "stale_timestamp")
    expected = sign(key, msg_id, ts, body).split(",", 1)[1].encode()
    for part in sig_hdr.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig.encode(), expected):
            return msg_id, ts
    raise AuthError(401, "bad_signature")


class ReplayStore:
    def __init__(self, store: Store):
        self.store = store

    async def claim(self, msg_id: str, ts: int, body_sha: str) -> dict[str, Any] | None:
        """Record ``msg_id``. Return None if new, else the earlier row (a replay)."""

        def _claim(db):
            now = time.time()
            db.execute("DELETE FROM webhook_ids WHERE seen_at < ?", (now - REPLAY_TTL_S,))
            prev = db.execute("SELECT * FROM webhook_ids WHERE id = ?", (msg_id,)).fetchone()
            if prev is not None:
                return dict(prev)
            db.execute(
                "INSERT INTO webhook_ids(id, ts, body_sha256, seen_at) VALUES(?,?,?,?)", (msg_id, ts, body_sha, now)
            )
            return None

        return await self.store.call(_claim)

    async def save_response(self, msg_id: str, response: bytes) -> None:
        await self.store.call(lambda db: db.execute("UPDATE webhook_ids SET response=? WHERE id=?", (response, msg_id)))


class WebhookAuth:
    """ASGI middleware. Paths in ``exempt`` (e.g. /healthz) skip authentication."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        key: bytes,
        replay: ReplayStore,
        log_path: Path,
        tolerance_s: int = 300,
        exempt: frozenset[str] = frozenset({"/healthz"}),
        clock: Callable[[], float] = time.time,
    ):
        self.app, self.key, self.replay = app, key, replay
        self.log_path, self.tolerance_s = log_path, tolerance_s
        self.exempt, self.clock = exempt, clock
        log_path.parent.mkdir(parents=True, exist_ok=True)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self.exempt:
            await self.app(scope, receive, send)
            return
        if scope["method"] != "POST":
            await _plain(send, 405, "method_not_allowed")  # we never stream (no SSE GET, no session DELETE)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        try:
            body = await _read_body(receive)
            msg_id, ts = verify(self.key, headers, body, now=self.clock(), tolerance_s=self.tolerance_s)
        except AuthError as e:
            self._log(e.status, e.reason, headers)
            await _plain(send, e.status, e.reason)
            return
        body_sha = hashlib.sha256(body).hexdigest()
        prev = await self.replay.claim(msg_id, ts, body_sha)
        if prev is not None:
            if prev["response"]:
                self._log(200, "repeated_webhook_id_first_result", headers)
                await _raw(send, 200, prev["response"])
                return
            self._log(200, "repeated_webhook_id_first_in_flight", headers)

        captured: list[bytes] = []
        ok = True

        async def replay_receive() -> dict[str, Any]:
            nonlocal body
            if body is not None:
                b, body = body, None
                return {"type": "http.request", "body": b, "more_body": False}
            return await receive()

        async def capture_send(message: dict[str, Any]) -> None:
            nonlocal ok
            if message["type"] == "http.response.start":
                ok = message.get("status", 500) == 200
            elif message["type"] == "http.response.body":
                captured.append(message.get("body", b""))
            await send(message)

        raw = body
        token = raw_body_var.set(raw)
        try:
            await self.app(scope, replay_receive, capture_send)
        finally:
            raw_body_var.reset(token)
        if ok and captured and prev is None:
            await self.replay.save_response(msg_id, b"".join(captured))

    def _log(self, status: int, reason: str, headers: dict[str, str]) -> None:
        rec = {
            "at": iso(utcnow()),
            "status": status,
            "reason": reason,
            "webhook_id": headers.get("webhook-id", "")[:80],
            "webhook_timestamp": headers.get("webhook-timestamp", "")[:20],
            "user_agent": headers.get("user-agent", "")[:120],
        }
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


class BodyTooLarge(AuthError):
    def __init__(self) -> None:
        super().__init__(413, "body_too_large")


async def _read_body(receive: Receive) -> bytes:
    chunks, size = [], 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            break
        chunk = msg.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY:
            raise BodyTooLarge()
        chunks.append(chunk)
        if not msg.get("more_body", False):
            break
    return b"".join(chunks)


async def _plain(send: Send, status: int, reason: str) -> None:
    await _raw(send, status, json.dumps({"error": reason}).encode(), content_type=b"application/json")


async def _raw(send: Send, status: int, body: bytes, content_type: bytes = b"application/json") -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", content_type), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})
