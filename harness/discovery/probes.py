"""Practice probes (PLAN.md D3): read the practice copy of the client's services before building.

Read-only and domain-independent: a tool is probed only if it takes no ``idempotency_key`` and its
name reads like a query (get/list/find/search/read/…). Tools with no required arguments go first,
then searches with plain queries; ids found in the answers (ticket, order, customer, page, …) feed
the ``get_*`` tools. Every call and answer is logged to ``probes.jsonl`` so the real response
shapes can be checked against the app before it goes live.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from harness.jsonutil import iso, utcnow
from harness.world.client import WorldClient, WorldError

log = logging.getLogger("vdh.probes")

READ_VERBS = re.compile(r"(^|_)(get|list|find|search|read|lookup|show|history|returns|status)(_|$)")
SKIP = {"view", "ask_person", "practice_reset", "mark_build_complete", "report_change_live"}
QUERIES = ["", "refund", "return", "order", "@"]
MAX_CALLS = 30
ID_KEY = re.compile(r"(^|_)(id|ids)$|^customer$|^email$|^sku$")


def _is_read(tool: dict[str, Any]) -> bool:
    name = tool.get("name", "")
    props = ((tool.get("inputSchema") or {}).get("properties") or {})
    return name not in SKIP and "idempotency_key" not in props and bool(READ_VERBS.search(name))


def _inner(res: Any) -> Any:
    if isinstance(res, dict) and isinstance(res.get("data"), dict):
        res = res["data"]
        if "response" in res:
            res = res["response"]
    return res


def _harvest(obj: Any, into: dict[str, set[str]], key: str = "") -> None:
    """Collect id-like scalars by their key name (ticket_id, order_id, customer, page_id, …)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            _harvest(v, into, k)
    elif isinstance(obj, list):
        for v in obj[:20]:
            _harvest(v, into, key.removesuffix("s") + "_id" if key.endswith("s") and not ID_KEY.search(key) else key)
    elif isinstance(obj, str | int) and key and ID_KEY.search(key) and str(obj).strip():
        into.setdefault(key, set()).add(str(obj))


def _stem(key: str) -> str:
    k = key.lower().removesuffix("_ids").removesuffix("_id")
    return k.removesuffix("s") if k.endswith("s") and len(k) > 3 else k


def _candidates(param: str, ids: dict[str, set[str]]) -> list[str]:
    if param == "query":
        return sorted(ids.get("email", set()) | ids.get("customer", set()) | ids.get("customer_id", set()))
    vals: set[str] = set()
    for k, v in ids.items():
        if k == param or _stem(k) == _stem(param):
            vals |= v
    return sorted(vals)


async def run_probes(world: dict[str, Any], tools: list[dict[str, Any]], out: Path) -> int:
    reads = [t for t in tools if _is_read(t)]
    if not reads:
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    ids: dict[str, set[str]] = {}
    seen: set[str] = set()
    calls = 0

    async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=15, max_attempts=2) as wc:

        async def probe(name: str, args: dict[str, Any]) -> None:
            nonlocal calls
            sig = name + json.dumps(args, sort_keys=True)
            if sig in seen or calls >= MAX_CALLS:
                return
            seen.add(sig)
            calls += 1
            try:
                res, err = await wc.call(name, args), None
            except WorldError as e:
                res, err = None, str(e)
            _harvest(_inner(res), ids)
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": iso(utcnow()), "tool": name, "args": args, "result": res, "error": err},
                                    default=str) + "\n")

        def required(t: dict[str, Any]) -> list[str]:
            return list((t.get("inputSchema") or {}).get("required") or [])

        def defaults(t: dict[str, Any]) -> dict[str, Any]:
            props = (t.get("inputSchema") or {}).get("properties") or {}
            return {"days": 365} if "days" in props else {}

        # 1. tools with nothing required, then plain searches
        for t in reads:
            if not required(t):
                await probe(t["name"], defaults(t))
        for t in reads:
            if required(t) == ["query"]:
                for q in QUERIES:
                    await probe(t["name"], {"query": q})
        # 2. id-driven reads, two passes so ids found in pass 1 feed pass 2
        for _ in range(2):
            for t in reads:
                req = required(t)
                if not req:
                    continue
                cands = {p: _candidates(p, ids) for p in req if p != "days"}
                if any(not v for v in cands.values()):
                    continue
                for i in range(2):
                    args = {p: v[min(i, len(v) - 1)] for p, v in cands.items()} | defaults(t)
                    await probe(t["name"], args)
    log.info("practice probes: %d read calls → %s", calls, out)
    return calls
