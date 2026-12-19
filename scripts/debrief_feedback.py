"""Turn a Sim Hours debrief into feedback for the next build of the same client.

The debrief names the cases graded wrong (its "Why" column); the replay (ATIF export of the run's
hash-chained event log) holds what each ticket said, the records the app read and every call it made.
This writes ``feedback/<client>/<sim_run_id>.md``: per wrong case, the ticket text, the order record,
what the app did, and (optional, labelled as such) the operator's reading of the cause. The grader's
expected outcome is never in the debrief, so it is never in this file.

    python scripts/debrief_feedback.py --replay docs/run-<id>.atif.json --client larkspur-pantry \
        --cases LK-1,LK-4 [--notes notes.json]

``notes.json``: {"LK-1": "operator's reading ..."}.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WRITES = (
    "payments_refund",
    "payments_issue_credit",
    "helpdesk_reply",
    "helpdesk_set_status",
    "teamchat_post",
    "teamchat_request_approval",
    "subscriptions_",
    "orders_update",
)


def events(replay: Path) -> list[dict]:
    d = json.loads(replay.read_text(encoding="utf-8"))
    evs = [e["body"] for s in d["steps"] for e in s["extra"]["swan"]["events"]]
    return sorted(evs, key=lambda b: b["seq"])


def case_md(evs: list[dict], case: str, note: str | None) -> str:
    n = case.split("-", 1)[1]
    prefix = case.split("-", 1)[0]
    rx = re.compile(rf"\b{prefix}[OS]?-{n}\b")
    ticket, order, did, summary = None, None, [], None
    for b in evs:
        p = b["payload"]
        if b["type"] == "endpoint.answered" and (p.get("output") or {}).get("request_id") == case:
            summary = p["output"].get("summary")
        if b["type"] != "service.called" or not rx.search(json.dumps(p, ensure_ascii=False)):
            continue
        tool = p.get("tool", "")
        if tool == "helpdesk_get_ticket" and ticket is None:
            ticket = (p.get("result") or {}).get("text")
        elif tool == "orders_get" and order is None:
            order = (p.get("result") or {}).get("order")
        elif tool.startswith(WRITES):
            args = {k: v for k, v in (p.get("params") or {}).items() if k != "idempotency_key"}
            if "text" in args:
                args["text"] = " ".join(str(args["text"]).split())[:240]
            did.append(f"`{tool}` {json.dumps(args, ensure_ascii=False)}")
    out = [f"## {case}: graded wrong outcome", "", f'Ticket text: "{ticket}"' if ticket else "Ticket text: (not read)"]
    if order:
        lines = "; ".join(
            f"{x.get('qty')} x {x.get('item')} ({x.get('kind')}) €{x.get('price')}" for x in order.get("lines", [])
        )
        out.append(
            f"Order {order.get('id')} (customer {order.get('customer')}): {lines}; total {order.get('total')} cents"
        )
    out.append("What the app did:")
    out += [f"- {x}" for x in did] or ["- (no writes)"]
    if summary:
        out.append(f"App's own summary: {summary}")
    if note:
        out += ["", f"Operator's reading (may be wrong; the mold's rules decide): {note}"]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay", required=True, type=Path)
    ap.add_argument("--client", required=True)
    ap.add_argument("--cases", required=True)
    ap.add_argument("--notes", type=Path)
    a = ap.parse_args()
    d = json.loads(a.replay.read_text(encoding="utf-8"))
    run_id = d["extra"]["swan"]["run_id"]
    score = d["extra"]["swan"]["grade"]["composite"]
    notes = json.loads(a.notes.read_text(encoding="utf-8")) if a.notes else {}
    evs = events(a.replay)
    cases = [c.strip() for c in a.cases.split(",") if c.strip()]
    head = (
        f"# Debrief feedback: Sim Hours run {run_id} (score {score})\n\n"
        f'Source: the run\'s debrief (cases graded "wrong outcome") and its replay `{a.replay.name}`. '
        "The debrief does not say what the right outcome was. For each case, find the rule in the mold that "
        "decides it, compare it with what the app did, and fix the code if the app broke the rule.\n\n"
    )
    body = "\n".join(case_md(evs, c, notes.get(c)) for c in cases)
    out = REPO / "feedback" / a.client / f"{run_id}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(head + body, encoding="utf-8")
    print(out.relative_to(REPO))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
