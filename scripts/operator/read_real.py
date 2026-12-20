# ruff: noqa  (kept as the operator ran it; only machine paths were replaced)
"""Operator script, run by hand on 2026-12-19 during Friday run 1 (CLAIMS.md, operator hand fix).
Read-only: fetch a few real Larkspur records with the live app's own world access (its token is read from
the app process's environment). Only the read tools below are allowed.
Usage: python scripts/operator/read_real.py '[["orders_get", {"order_id": "LRO-3"}]]' <app pid>
"""

import asyncio, json, sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))
from harness.world.client import WorldClient, WorldError

env = dict(l.split("=", 1) for l in open(f"/proc/{sys.argv[2]}/environ").read().split("\0") if "=" in l)
READ_ONLY = {
    "helpdesk_get_ticket",
    "orders_get",
    "orders_get_subscription",
    "orders_search",
    "payments_get",
    "helpdesk_search",
    "kitchen_get_cutoffs",
}


async def main(calls):
    async with WorldClient(env["VDH_WORLD_MCP_URL"], env["VDH_APP_TOKEN"], timeout_s=30, max_attempts=3) as wc:
        for tool, args in calls:
            assert tool in READ_ONLY, tool
            try:
                r = await wc.call(tool, args)
            except WorldError as e:
                r = {"ERROR": str(e)[:300]}
            print(f"### {tool} {json.dumps(args)}\n{json.dumps(r, indent=1, default=str)[:2500]}\n")


asyncio.run(main(json.loads(sys.argv[1])))
