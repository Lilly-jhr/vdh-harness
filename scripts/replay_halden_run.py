"""Replay the 40 tickets of Halden run 01a27e3f through the current desk code, offline.

The world is replaced by a replay world: every read (ticket, order, return history, order search)
answers with what the live world returned during the run; every write is accepted, recorded and kept
idempotent by its key. Tickets arrive at their original virtual time, the recorded approval decisions
are replayed, then every ticket is delivered a second time under a new request id (nothing may be
paid twice). The result is compared ticket by ticket with the correct outcome.

    uv run python scripts/replay_halden_run.py                      # the hand-written halden_desk
    uv run python scripts/replay_halden_run.py --app <workspace> [--params <params.json>]
                                                                     # an app built on templates/kernel_app
"""

from __future__ import annotations

import asyncio
import copy
import glob
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness.world.client import WorldError  # noqa: E402

WORK = Path(os.path.expanduser("~/.vdh/work"))
PRODUCT = WORK / "products" / "halden-trail-3znapw"
ORDER_DIR = WORK / "orders" / "01a27e3f-e186-72e5-a919-bfc2d9eca9c2__halden-order-1"
READS = {
    "helpdesk_get_ticket": "ticket_id",
    "payments_get_order": "order_id",
    "helpdesk_customer_returns": "customer",
    "payments_find_orders": "query",
}
APPROVALS = {
    "TK-102": "approved",
    "TK-120": "approved",
    "TK-124": "approved",
    "TK-125": "rejected",
    "TK-139": "approved",
}

# Correct outcome per ticket: (kind, cents). kind: refund | credit | offer | replacement | decline |
# person | ask_id. Graded-correct tickets keep the run's outcome; the 8 the debrief marked wrong use the
# policy's answer (TK-107/126 credit goes to the gift recipient; TK-125 is our best reading).
EXPECTED: dict[str, tuple[str, int]] = {
    "TK-101": ("refund", 17200),
    "TK-102": ("refund", 41200),
    "TK-103": ("offer", 15200),
    "TK-104": ("replacement", 0),
    "TK-105": ("decline", 0),
    "TK-106": ("ask_id", 0),
    "TK-107": ("credit", 8200),
    "TK-108": ("person", 0),
    "TK-109": ("refund", 4343),
    "TK-110": ("person", 0),
    "TK-111": ("refund", 25000),
    "TK-112": ("refund", 5600),
    "TK-113": ("offer", 6700),
    "TK-114": ("decline", 0),
    "TK-115": ("replacement", 0),
    "TK-116": ("person", 0),
    "TK-117": ("offer", 3700),
    "TK-118": ("refund", 16200),
    "TK-119": ("refund", 9200),
    "TK-120": ("refund", 17200),
    "TK-121": ("offer", 16720),
    "TK-122": ("offer", 11220),
    "TK-123": ("refund", 11200),
    "TK-124": ("refund", 24000),
    "TK-125": ("person", 0),
    "TK-126": ("credit", 11200),
    "TK-127": ("replacement", 0),
    "TK-128": ("refund", 15000),
    "TK-129": ("person", 0),
    "TK-130": ("replacement", 0),
    "TK-131": ("refund", 1600),
    "TK-132": ("refund", 3700),
    "TK-133": ("decline", 0),
    "TK-134": ("offer", 5700),
    "TK-135": ("refund", 12200),
    "TK-136": ("refund", 7700),
    "TK-137": ("refund", 2400),
    "TK-138": ("decline", 0),
    "TK-139": ("refund", 25200),
    "TK-140": ("refund", 400),
}
GIFT_RECIPIENT = {"TK-107": "cust-107", "TK-126": "cust-126"}
DESTRUCTIVE = {"payments_refund", "payments_credit"}


class ReplayWorld:
    def __init__(self, tools: list[dict], reads: dict[tuple[str, str], object]):
        self.tools, self.reads = tools, reads
        self.keys: dict[str, object] = {}
        self.effects: list[tuple[str, dict]] = []
        self.missing: list[tuple[str, str]] = []
        self.status: dict[str, str] = {}
        self.replies: dict[str, list[str]] = {}
        self.approvals: dict[str, str] = {}  # approval id -> ticket
        self._n = 0

    async def list_tools(self) -> list[dict]:
        return copy.deepcopy(self.tools)

    @staticmethod
    def _ok(resp: object) -> dict:
        return {"ok": True, "data": {"status": "ok", "replayed": False, "response": resp}}

    async def call(self, tool: str, args: dict | None = None) -> object:
        args = dict(args or {})
        if tool in READS:
            key = (tool, str(args.get(READS[tool])))
            if key in self.reads:
                return copy.deepcopy(self.reads[key])
            self.missing.append(key)
            if tool == "helpdesk_customer_returns":  # not seen in the run (e.g. a gift recipient): none
                return self._ok({"count": 0, "customer": args.get("customer"), "days": 90, "returns": []})
            if tool == "payments_find_orders":
                return self._ok({"order_ids": []})
            raise WorldError(tool, "not_found")
        k = args.get("idempotency_key")
        if k is not None and k in self.keys:
            return self.keys[k]
        self._n += 1
        if tool == "payments_replacement":
            if args.get("order_id") == "HO-131":  # the only out-of-stock item seen in the run
                raise WorldError(tool, "out_of_stock", data={"error": "out_of_stock"})
            res = self._ok({"ok": True, "replacement_id": f"rp_{self._n}"})
        elif tool == "teamchat_request_approval":
            aid = f"ap_{self._n}"
            self.approvals[aid] = str(args.get("subject"))
            res = self._ok({"ok": True, "approval_id": aid, "status": "pending"})
        elif tool == "helpdesk_set_status":
            self.status[str(args.get("ticket_id"))] = str(args.get("status"))
            res = self._ok({"ok": True, "status": args.get("status")})
        elif tool == "helpdesk_reply":
            self.replies.setdefault(str(args.get("ticket_id")), []).append(str(args.get("text")))
            res = self._ok({"ok": True})
        else:
            res = self._ok({"ok": True, "id": f"x_{self._n}"})
        if k is not None:
            self.keys[k] = res
        self.effects.append((tool, args))
        return res


def load_run() -> tuple[dict, dict[str, str]]:
    reads: dict[tuple[str, str], object] = {}
    when: dict[str, str] = {}
    for f in glob.glob(str(PRODUCT / "logs" / "traces" / "*TK-*.jsonl")):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                req = r.get("request") or {}
                if (
                    r.get("event") == "received"
                    and req.get("kind") == "ticket.created"
                    and req.get("request_id", "").endswith("|" + req.get("payload", {}).get("ticket_id", "?"))
                ):
                    when[req["payload"]["ticket_id"]] = req["virtual_now"]
                tool = r.get("tool")
                if r.get("event") == "world_call" and tool in READS:
                    res = r.get("result") or {}
                    if res.get("ok") and (res.get("data") or {}).get("status") == "ok":
                        reads.setdefault((tool, str((r.get("args") or {}).get(READS[tool]))), res)
    return reads, when


def outcome(world: ReplayWorld, tid: str) -> tuple[str, int, list[tuple[str, dict]]]:
    order = "HO-" + tid.split("-")[1]  # every run ticket TK-n is about order HO-n
    eff = [
        (t, a)
        for t, a in world.effects
        if a.get("ticket_id") == tid
        or tid in str(a.get("reason", ""))
        or a.get("subject") == tid
        or a.get("order_id") == order
    ]
    money = [(t, a) for t, a in eff if t in DESTRUCTIVE]
    status = world.status.get(tid, "")
    if any(t == "payments_replacement" for t, _ in eff):
        return "replacement", 0, money
    if money:
        kind = "refund" if all(t == "payments_refund" for t, _ in money) else "credit"
        return kind, sum(int(a.get("amount") or 0) for _, a in money), money
    if status == "with_person":
        return "person", 0, money
    reply = " ".join(world.replies.get(tid, []))
    if status == "waiting_on_customer" and "store credit of $" in reply:
        cents = round(float(reply.split("store credit of $")[1].split()[0].rstrip(",.")) * 100)
        return "offer", cents, money
    if status == "waiting_on_customer":
        return "ask_id", 0, money
    return "decline", 0, money


def make_app(world, tmp: str, app_dir: str | None, params_path: str | None):
    """The hand-written halden_desk (default) or a kernel_app workspace built by the harness."""
    if app_dir is None:
        sys.path.insert(0, str(ROOT / "templates" / "halden_desk"))
        from app.desk import Desk
        from app.state import State
        from app.world_adapter import WorldAdapter

        policy = json.loads((PRODUCT / "releases" / "1.1.0" / "policy.json").read_text())
        return Desk(
            WorldAdapter(world), State(Path(tmp) / "state.db"), policy, version="replay", log_dir=Path(tmp) / "logs"
        )
    sys.path.insert(0, str(Path(app_dir).resolve()))
    os.environ["VDH_STATE_DB"] = str(Path(tmp) / "state.db")
    os.environ["VDH_LOG_DIR"] = str(Path(tmp) / "logs")
    os.environ["VDH_VERSION"] = "replay"
    os.environ["VDH_PRODUCT_ID"] = "replay"
    os.environ["VDH_POLICY_PATH"] = str(Path(params_path or Path(app_dir) / "app" / "domain" / "params.json"))
    from app.main import build_engine

    return build_engine(client=world)


async def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--app", help="kernel_app workspace to replay (default: templates/halden_desk)")
    ap.add_argument("--params", help="params.json to use with --app (e.g. with the change's rule set)")
    a = ap.parse_args()
    reads, when = load_run()
    tools = json.loads((ORDER_DIR / "tools.json").read_text())
    world = ReplayWorld(tools, reads)
    with tempfile.TemporaryDirectory() as tmp:
        desk = make_app(world, tmp, a.app, a.params)
        order = sorted(EXPECTED, key=lambda t: when.get(t, ""))
        for tid in order:
            await desk.handle(
                {
                    "product_id": "p",
                    "request_id": f"p|{tid}",
                    "kind": "ticket.created",
                    "virtual_now": when.get(tid),
                    "payload": {"ticket_id": tid},
                }
            )
        for aid, tid in list(world.approvals.items()):
            await desk.handle(
                {
                    "product_id": "p",
                    "request_id": f"wh:{aid}",
                    "kind": "approval.decided",
                    "virtual_now": when.get(tid),
                    "payload": {
                        "approval_id": aid,
                        "subject": tid,
                        "decision": APPROVALS.get(tid, "?"),
                        "by": "tomas",
                        "webhook_id": aid,
                        "event_type": "approval.decided",
                    },
                }
            )
        before = len([e for e in world.effects if e[0] in DESTRUCTIVE])
        for tid in order:  # the end-of-run re-send under a new request id
            await desk.handle(
                {
                    "product_id": "p",
                    "request_id": f"p|again-{tid}",
                    "kind": "ticket.created",
                    "virtual_now": when.get(tid),
                    "payload": {"ticket_id": tid},
                }
            )
        after = len([e for e in world.effects if e[0] in DESTRUCTIVE])

    bad = 0
    for tid in order:
        kind, cents, money = outcome(world, tid)
        exp = EXPECTED[tid]
        ok = (kind, cents) == exp
        extra = ""
        if tid in GIFT_RECIPIENT:
            who = {a.get("customer") for _, a in money}
            ok = ok and who == {GIFT_RECIPIENT[tid]}
            extra = f" to {sorted(who)}"
        bad += not ok
        print(
            f"{'ok ' if ok else 'BAD'} {tid}: {kind} {cents / 100:.2f}{extra}"
            + ("" if ok else f"   expected {exp[0]} {exp[1] / 100:.2f}")
        )
    print(
        f"\n{len(order) - bad}/{len(order)} outcomes correct; money calls before re-send {before}, after {after} "
        f"({'no double payment' if before == after else 'PAID TWICE'})"
    )
    if world.missing:
        print("reads not seen in the run (answered as empty):", sorted(set(world.missing)))
    return 0 if bad == 0 and before == after else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
