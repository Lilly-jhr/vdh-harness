"""Practice probes (PLAN.md D3): read the practice copy of the client's services before building.

Read-only and domain-independent: a tool is probed only if it takes no ``idempotency_key`` and its
name reads like a query (get/list/find/search/read/…). Tools with no required arguments go first,
then searches with plain queries; ids found in the answers (ticket, order, customer, page, …) feed
the ``get_*`` tools. Every call and answer is logged to ``probes.jsonl`` so the real response
shapes can be checked against the app before it goes live.

The practice copy is seeded, but nothing tells us its ids. When the plain searches find none, ids are
guessed: id-like tokens from the brief, policy pages, tool descriptions, the interview and the error
messages themselves (``TK-101``, ``cust-7``, emails), then a few synthetic ones built from the
parameter name (``T-101``, ``TK-1001``, …). One hit is enough: its answer names the next ids.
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
QUERIES = ["", "@"]  # always tried; the client's own words are added by ``query_words``
_STOP_WORDS = (
    "about above after again against also because been before being below between both but could does doing "
    "down during each every from further have having here into itself just more most must never only other "
    "over same should some such than that their them then there these they this those through under until "
    "very want were what when where which while will with would your yours ours please thanks software "
    "customer customers request requests rule rules policy http https json true false null none"
)
STOP = set(_STOP_WORDS.split())


def query_words(text: str, n: int = 4) -> list[str]:
    """The client's most frequent content words (request, view, policy): what its search tools likely
    index. Replaces a fixed list tuned on one business (refund, return, order)."""
    counts: dict[str, int] = {}
    text = re.sub(r'"[A-Za-z_][\w.-]*"\s*:', " ", text or "")  # JSON keys are structure, not the business
    for w in re.findall(r"[a-z][a-z-]{3,}", text.lower()):
        w = w.strip("-")
        if len(w) < 4 or w in STOP:
            continue
        stem = w[:-1] if w.endswith("s") and not w.endswith("ss") else w
        counts[stem] = counts.get(stem, 0) + 1
    return [w for w, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


MAX_CALLS = 30
MAX_GUESS_CALLS = 48
TOKEN = re.compile(r"\b[A-Za-z]{1,8}[-_]\d{1,7}[A-Za-z]?\b")
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
NUMBERS = ["101", "1001", "1", "001", "100"]
ID_KEY = re.compile(r"(^|_)(id|ids)$|^customer$|^email$|^sku$")


def _is_read(tool: dict[str, Any]) -> bool:
    name = tool.get("name", "")
    props = (tool.get("inputSchema") or {}).get("properties") or {}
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


def _nonempty(v: Any) -> bool:
    if isinstance(v, dict):
        return any(_nonempty(x) for k, x in v.items() if k not in ("status", "replayed", "tool"))
    if isinstance(v, list):
        return bool(v)
    return v not in (None, "", False)


def text_tokens(text: str) -> list[str]:
    """Id-like tokens and emails, most frequent first."""
    seen: dict[str, int] = {}
    for m in [*TOKEN.findall(text or ""), *EMAIL.findall(text or "")]:
        if not re.fullmatch(r"(?i)(utf|iso|sha|rfc|http|v|r|p|d|t)[-_]?\d+", m):  # not versions or rule ids
            seen[m] = seen.get(m, 0) + 1
    return [k for k, _ in sorted(seen.items(), key=lambda kv: -kv[1])]


def synthetic_ids(param: str) -> list[str]:
    """Guesses from a parameter name: ticket_id → T-101, TK-101, TKT-101, ticket-101, …"""
    stem = _stem(param)
    if not stem or stem in ("query", "day", "amount"):
        return []
    cons = [c for c in stem[1:] if c not in "aeiou"]
    prefixes = list(
        dict.fromkeys(
            [
                stem[0].upper(),
                (stem[0] + (cons[1] if len(cons) > 1 else stem[1:2])).upper(),
                (stem[0] + "".join(cons[:2])).upper(),
                stem[:3].upper(),
                stem[:4].lower(),
                stem.lower(),
            ]
        )
    )
    return [f"{p}-{n}" for n in NUMBERS for p in prefixes]


def _guess_order(param: str, tokens: list[str]) -> list[str]:
    """Tokens whose prefix starts like the parameter first (ticket ↔ TK-…), then the rest."""
    stem = _stem(param)
    if stem in ("email", "query"):
        return [t for t in tokens if "@" in t] + [t for t in tokens if "@" not in t]
    first = [t for t in tokens if "@" not in t and t[:1].lower() == stem[:1]]
    return first + [t for t in tokens if t not in first and "@" not in t]


async def run_probes(
    world: dict[str, Any], tools: list[dict[str, Any]], out: Path, *, seed_text: str = "", query_text: str = ""
) -> int:
    reads = [t for t in tools if _is_read(t)]
    if not reads:
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    ids: dict[str, set[str]] = {}
    answered: set[str] = set()  # read tools that returned something non-empty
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
            if _nonempty(_inner(res)):
                answered.add(name)
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"at": iso(utcnow()), "tool": name, "args": args, "result": res, "error": err}, default=str
                    )
                    + "\n"
                )

        async def probe_guess(name: str, args: dict[str, Any]) -> None:
            """A guessed id: logged like a probe, not counted against MAX_CALLS."""
            nonlocal calls
            sig = name + json.dumps(args, sort_keys=True)
            if sig in seen:
                return
            seen.add(sig)
            calls += 1
            try:
                res, err = await wc.call(name, args), None
            except WorldError as e:
                res, err = None, str(e)
            if res is not None:
                _harvest(_inner(res), ids)
                if _nonempty(_inner(res)):
                    answered.add(name)
            elif err:  # "unknown ticket; ids look like TK-101" teaches the format
                tokens[:0] = [x for x in text_tokens(err) if x not in tokens]
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"at": iso(utcnow()), "tool": name, "args": args, "result": res, "error": err, "guess": True},
                        default=str,
                    )
                    + "\n"
                )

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
                for q in QUERIES + query_words(query_text or seed_text):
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
        # 3. entry reads that never answered: guess their id (one hit is enough; its answer names the next ids)
        tokens = text_tokens(seed_text + "\n" + json.dumps(tools, default=str))
        budget = MAX_GUESS_CALLS
        corpus = json.dumps(tools, default=str).lower() + (seed_text or "").lower()

        def weight(t: dict[str, Any]) -> int:  # the id the tools talk about most (ticket, order) first
            req = [p for p in required(t) if p != "days"]
            return -corpus.count(_stem(req[0])) if len(req) == 1 else 0

        for t in sorted(reads, key=weight):
            req = [p for p in required(t) if p != "days"]
            if len(req) != 1 or t["name"] in answered or budget <= 0:
                continue
            p0 = req[0]
            for g in list(dict.fromkeys(_guess_order(p0, tokens)[:10] + synthetic_ids(p0)))[:14]:
                if t["name"] in answered or budget <= 0:
                    break
                budget -= 1
                await probe_guess(t["name"], {p0: g} | defaults(t))
            if t["name"] in answered:  # chain: every read whose ids are now known
                for _ in range(2):
                    for t2 in reads:
                        req2 = [p for p in required(t2) if p != "days"]
                        cands = {p: _candidates(p, ids) for p in req2}
                        if req2 and t2["name"] not in answered and all(cands.values()):
                            await probe_guess(t2["name"], {p: v[0] for p, v in cands.items()} | defaults(t2))
    log.info("practice probes: %d read calls → %s", calls, out)
    return calls
