"""Local stand-in for the Sim Hours contract check: drives OUR front door like Sim Hours does.

Every POST is an MCP JSON-RPC message signed with Standard Webhooks headers (no Authorization
header). Run the fake world and the harness first, then:

    uv run python -m tests.fakes.fake_world --port 9100          # prints the two tokens
    uv run python scripts/sim_contract_check.py --world-url http://127.0.0.1:9100/mcp \\
        --factory-token fac_... --app-token app_...

Prints a pass/fail table per rule and exits non-zero on any failure. World-side checks
(mark_build_complete / report_change_live received) use the fake world's ``GET /_calls`` and are
reported SKIP against a world without it.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from harness.frontdoor.auth import sign

PROTOCOL_VERSION = "2025-06-18"


class FrontDoor:
    def __init__(self, url: str, secret: str, timeout_s: float = 150.0):
        if not secret.startswith("whsec_"):
            raise SystemExit("secret must start with whsec_ (use --secret or SIMHOURS_WEBHOOK_SECRET)")
        self.url, self.key = url, base64.b64decode(secret.removeprefix("whsec_"))
        self.http = httpx.Client(timeout=timeout_s)
        self.session_id: str | None = None
        self._id = 0

    def raw(
        self, msg: dict[str, Any], *, msg_id: str | None = None, ts: int | None = None, key: bytes | None = None
    ) -> httpx.Response:
        body = json.dumps(msg).encode()
        msg_id = msg_id or f"msg_{uuid.uuid4().hex}"
        ts = int(time.time()) if ts is None else ts
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": PROTOCOL_VERSION,
            "webhook-id": msg_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": sign(key or self.key, msg_id, ts, body),
        }
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        r = self.http.post(self.url, content=body, headers=headers)
        if sid := r.headers.get("mcp-session-id"):
            self.session_id = sid
        return r

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        r = self.raw({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}})
        if r.status_code != 200:
            raise RuntimeError(f"{method}: HTTP {r.status_code} {r.text[:300]}")
        body = _decode(r)
        if "error" in body:
            raise RuntimeError(f"{method}: {body['error']}")
        return body.get("result", {})

    def notify(self, method: str) -> None:
        self.raw({"jsonrpc": "2.0", "method": method})

    def tool(self, name: str, args: dict[str, Any] | None = None) -> Any:
        res = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise RuntimeError(f"{name} returned isError: {text[:300]}")
        sc = res.get("structuredContent")
        if sc is not None:
            return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
        try:
            return json.loads(text)
        except ValueError:
            return text


def _decode(r: httpx.Response) -> dict[str, Any]:
    if "text/event-stream" in r.headers.get("content-type", ""):
        last: dict[str, Any] = {}
        for block in r.text.split("\n\n"):
            data = "\n".join(ln[5:].lstrip() for ln in block.splitlines() if ln.startswith("data:"))
            if data:
                obj = json.loads(data)
                if "result" in obj or "error" in obj:
                    last = obj
        return last
    return r.json() if r.content else {}


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def add(self, rule: str, ok: bool | None, detail: str = "") -> bool:
        self.rows.append((rule, {True: "PASS", False: "FAIL", None: "SKIP"}[ok], detail))
        mark = {True: "PASS", False: "FAIL", None: "SKIP"}[ok]
        print(f"  [{mark}] {rule}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    def print_table(self) -> int:
        w = max(len(r[0]) for r in self.rows)
        print("\n" + "rule".ljust(w) + "  result  detail")
        print("-" * (w + 40))
        for rule, res, detail in self.rows:
            print(f"{rule.ljust(w)}  {res:<6}  {detail[:100]}")
        fails = sum(r[1] == "FAIL" for r in self.rows)
        print(f"\n{len(self.rows) - fails}/{len(self.rows)} not failed, {fails} failed")
        return 1 if fails else 0


def world_calls(world_url: str) -> list[dict[str, Any]] | None:
    base = world_url.rsplit("/mcp", 1)[0]
    try:
        r = httpx.get(f"{base}/_calls", timeout=5)
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


def wait_live(fd: FrontDoor, order_id: str, timeout_s: float) -> tuple[dict[str, Any] | None, list[str]]:
    seen: list[str] = []
    end = time.monotonic() + timeout_s
    st: dict[str, Any] | None = None
    while time.monotonic() < end:
        st = fd.tool("order_status", {"order_id": order_id})
        state = st.get("state") if isinstance(st, dict) else None
        if not seen or seen[-1] != state:
            seen.append(str(state))
        if state in ("live", "failed"):
            return st, seen
        time.sleep(1.0)
    return st, seen


def deliver(fd: FrontDoor, rep: Report, label: str, args: dict[str, Any], deadline_s: float) -> dict[str, Any] | None:
    t0 = time.monotonic()
    try:
        res = fd.tool("deliver", args)
    except RuntimeError as e:
        rep.add(label, False, str(e))
        return None
    dt = time.monotonic() - t0
    ok = (
        isinstance(res, dict)
        and res.get("request_id") == args["request_id"]
        and res.get("status") in ("handled", "deferred", "rejected")
        and dt < deadline_s
    )
    rep.add(
        label,
        ok,
        f"{res.get('status') if isinstance(res, dict) else res!r} by "
        f"{res.get('served_by_version') if isinstance(res, dict) else '?'} in {dt:.2f}s",
    )
    return res if isinstance(res, dict) else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:8080/mcp")
    ap.add_argument("--secret", default=os.environ.get("SIMHOURS_WEBHOOK_SECRET", ""))
    ap.add_argument("--world-url", default="http://127.0.0.1:9100/mcp")
    ap.add_argument("--factory-token", required=True)
    ap.add_argument("--app-token", required=True)
    ap.add_argument("--live-timeout", type=float, default=120.0)
    ap.add_argument("--deadline", type=float, default=60.0, help="per-delivery deadline in seconds")
    a = ap.parse_args()

    fd, rep = FrontDoor(a.url, a.secret), Report()
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    vnow = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)

    print(f"contract check against {a.url} (run {run_id})")
    # ---- auth rules first, on a fresh message each ------------------------------------------
    probe = {"jsonrpc": "2.0", "id": 9001, "method": "tools/list", "params": {}}
    r = fd.raw(probe, key=b"not-the-secret-key-at-all-000000")
    rep.add("auth: bad signature rejected (401)", r.status_code == 401, f"HTTP {r.status_code}")
    r = fd.raw(probe, ts=int(time.time()) - 600)
    rep.add("auth: stale timestamp rejected (401)", r.status_code == 401, f"HTTP {r.status_code}")

    try:
        init = fd.rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "sim-contract-check", "version": "1"},
            },
        )
        fd.notify("notifications/initialized")
        rep.add("mcp: initialize", True, str(init.get("serverInfo", {})))
    except RuntimeError as e:
        rep.add("mcp: initialize", False, str(e))
        return rep.print_table()

    replay_id = f"msg_{uuid.uuid4().hex}"
    probe = {"jsonrpc": "2.0", "id": 9002, "method": "tools/list", "params": {}}
    first = fd.raw(probe, msg_id=replay_id)
    again = fd.raw(probe, msg_id=replay_id)
    # contract: a retry re-sends the same webhook-id (new timestamp/signature); answer with the first result
    rep.add(
        "auth: repeated webhook-id → first result",
        first.status_code == 200 and again.status_code == 200 and first.content == again.content,
        f"first HTTP {first.status_code}, repeat HTTP {again.status_code}",
    )

    try:
        names = {t["name"] for t in fd.rpc("tools/list").get("tools", [])}
        need = {"describe", "submit_order", "order_status", "deliver"}
        rep.add("tools/list: all four tools", need <= names, f"missing {sorted(need - names)}" if need - names else "")
    except RuntimeError as e:
        rep.add("tools/list: all four tools", False, str(e))

    try:
        d = fd.tool("describe")
        rep.add("describe answers", isinstance(d, dict) and str(d.get("contract_version")) == "1", json.dumps(d)[:100])
    except RuntimeError as e:
        rep.add("describe answers", False, str(e))

    # ---- new product ------------------------------------------------------------------------
    world = {
        "mcp_url": a.world_url,
        "factory_token": a.factory_token,
        "app_token": a.app_token,
        "expires_at": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
    }
    order_id = f"ord_{uuid.uuid4().hex[:8]}"
    try:
        sub = fd.tool(
            "submit_order",
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": "new_product",
                "client_name": "Test shop",
                "request_text": "Answer the contract check shop's helpdesk tickets.",
                "world": world,
                "virtual_now": vnow.isoformat(),
            },
        )
    except RuntimeError as e:
        rep.add("submit_order new_product accepted", False, str(e))
        return rep.print_table()
    product_id = sub.get("product_id") if isinstance(sub, dict) else None
    rep.add(
        "submit_order new_product accepted",
        bool(isinstance(sub, dict) and sub.get("accepted") and product_id),
        json.dumps(sub)[:100],
    )
    if not product_id:
        return rep.print_table()

    dup = fd.tool(
        "submit_order",
        {
            "order_id": order_id,
            "run_id": run_id,
            "kind": "new_product",
            "client_name": "Test shop",
            "request_text": "Answer the contract check shop's helpdesk tickets.",
            "world": world,
            "virtual_now": vnow.isoformat(),
        },
    )
    rep.add("submit_order repeat returns same product", isinstance(dup, dict) and dup.get("product_id") == product_id)

    st, seen = wait_live(fd, order_id, a.live_timeout)
    rep.add("order_status reaches live", bool(st and st.get("state") == "live"), " → ".join(seen))
    calls = world_calls(a.world_url)
    if calls is None:
        rep.add("world got mark_build_complete", None, "world has no /_calls")
    else:
        mbc = [c for c in calls if c["tool"] == "mark_build_complete" and not c["error"]]
        rep.add("world got mark_build_complete", len(mbc) >= 1, f"{len(mbc)} call(s)")

    # ---- traffic ----------------------------------------------------------------------------
    rid = f"req_{uuid.uuid4().hex[:10]}"
    dl = {
        "product_id": product_id,
        "request_id": rid,
        "kind": "ticket.created",
        "virtual_now": (vnow + timedelta(minutes=1)).isoformat(),
        "payload": {
            "ticket_id": "T-1",
            "order_id": "O-1",
            "subject": "Return request",
            "body": "I want to return my tent.",
        },
    }
    r1 = deliver(fd, rep, "deliver ticket.created answered in time", dl, a.deadline)
    r2 = deliver(fd, rep, "deliver same request_id answered", dl, a.deadline)
    rep.add("same request_id → identical result", r1 is not None and r1 == r2, "" if r1 == r2 else f"{r1} vs {r2}")
    v1 = r1.get("served_by_version") if r1 else None
    rep.add("served_by_version recorded", bool(v1), str(v1))

    # ---- change order -----------------------------------------------------------------------
    chg_id = f"ord_{uuid.uuid4().hex[:8]}"
    try:
        chg = fd.tool(
            "submit_order",
            {
                "order_id": chg_id,
                "run_id": run_id,
                "kind": "change",
                "product_id": product_id,
                "client_name": "Test shop",
                "request_text": "From now on, sign every reply 'The Test shop team'.",
                "world": world,
                "virtual_now": (vnow + timedelta(minutes=2)).isoformat(),
            },
        )
        rep.add(
            "submit_order change accepted", isinstance(chg, dict) and bool(chg.get("accepted")), json.dumps(chg)[:100]
        )
    except RuntimeError as e:
        rep.add("submit_order change accepted", False, str(e))

    # traffic keeps flowing during the change-over
    deliver(
        fd,
        rep,
        "deliver during change-over answered",
        {
            **dl,
            "request_id": f"req_{uuid.uuid4().hex[:10]}",
            "virtual_now": (vnow + timedelta(minutes=2, seconds=10)).isoformat(),
        },
        a.deadline,
    )

    st, seen = wait_live(fd, chg_id, a.live_timeout)
    rep.add("change order reaches live", bool(st and st.get("state") == "live"), " → ".join(seen))
    calls = world_calls(a.world_url)
    if calls is None:
        rep.add("world got report_change_live", None, "world has no /_calls")
    else:
        rcl = [c for c in calls if c["tool"] == "report_change_live" and not c["error"]]
        rep.add("world got report_change_live", len(rcl) >= 1, f"{len(rcl)} call(s)")

    r3 = deliver(
        fd,
        rep,
        "deliver after change answered",
        {**dl, "request_id": f"req_{uuid.uuid4().hex[:10]}", "virtual_now": (vnow + timedelta(minutes=3)).isoformat()},
        a.deadline,
    )
    v2 = r3.get("served_by_version") if r3 else None
    rep.add("after change served by new version", bool(v2) and v2 != v1, f"{v1} → {v2}")

    r4 = deliver(fd, rep, "duplicate of pre-change request → first result", dl, a.deadline)
    rep.add("pre-change duplicate keeps v1 answer", r4 == r1)

    deliver(
        fd,
        rep,
        "deliver schedule.<name> answered",
        {
            "product_id": product_id,
            "request_id": f"req_{uuid.uuid4().hex[:10]}",
            "kind": "schedule.daily_sweep",
            "virtual_now": (vnow + timedelta(minutes=4)).isoformat(),
            "payload": {},
        },
        a.deadline,
    )

    bad = fd.tool(
        "deliver",
        {
            "product_id": "no-such-product",
            "request_id": f"req_{uuid.uuid4().hex[:10]}",
            "kind": "ticket.created",
            "virtual_now": vnow.isoformat(),
            "payload": {},
        },
    )
    rep.add(
        "unknown product_id → rejected",
        isinstance(bad, dict) and bad.get("status") == "rejected",
        json.dumps(bad)[:100],
    )

    return rep.print_table()


if __name__ == "__main__":
    sys.exit(main())
