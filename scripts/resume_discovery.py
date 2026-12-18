"""Resume an order's discovery while it waits at the review gate (VDH_REVIEW_GATE=1).

Asks the questions from the harness's own plan that were never asked (same planner, same interview
code), appending to the same conversation log. Nothing is written by hand: the questions come from
``plan_queues`` and the stopping rules from ``interview``.

    uv run python scripts/resume_discovery.py <order_id> --dry-run
    uv run python scripts/resume_discovery.py <order_id> --budget 35
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from harness.config import Settings
from harness.discovery.interview import _people, _render_md, interview, plan_queues, policy_text_of
from harness.jsonutil import iso, utcnow
from harness.secrets import SecretBox
from harness.world.client import WorldClient, WorldError

ASK_LIMIT = 60  # ask_person calls per order in the world


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("order_id")
    ap.add_argument("--budget", type=int, default=35)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    wd = Settings().workdir
    odir = wd / "orders" / a.order_id
    db = sqlite3.connect(wd / "harness.db")
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT * FROM orders WHERE order_id=?", (a.order_id,)).fetchone()
    if row is None:
        raise SystemExit(f"no order {a.order_id}")
    if (odir / "APPROVE").exists():
        raise SystemExit("order already approved: discovery can no longer change the build")
    world = json.loads(SecretBox(wd).open(row["raw_sealed"]))["world"]
    view = json.loads((odir / "view.json").read_text())
    pages = json.loads((odir / "policy_pages.json").read_text()) if (odir / "policy_pages.json").exists() else None
    conv = next((wd / "conversations").glob(f"*/{a.order_id}.jsonl"))

    done = [json.loads(line) for line in conv.read_text().splitlines() if line.strip()]
    asked = {(r["persona_id"], r["question"]) for r in done}
    asked_q = {q for _, q in asked}
    queues = {
        pid: [q for q in qs if q not in asked_q] for pid, qs in plan_queues(view, None, policy_text_of(pages)).items()
    }
    queues = {pid: qs for pid, qs in queues.items() if qs}
    budget = min(a.budget, ASK_LIMIT - len(done) - 3)
    print(
        f"{len(done)} asked so far; {sum(map(len, queues.values()))} planned questions not yet asked; budget {budget}"
    )
    for pid, qs in queues.items():
        for q in qs:
            print(f"  {pid}: {q[:150]}")
    if a.dry_run or budget <= 0:
        return

    turn0 = max((r.get("turn", 0) for r in done), default=0)

    def record(rec: dict) -> None:
        rec = {**rec, "turn": turn0 + rec["turn"], "resumed": True}
        with open(conv, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at_utc": iso(utcnow()), **rec}, default=str) + "\n")
        ans = rec["answer"]
        reply = ans.get("reply") if isinstance(ans, dict) else ans
        print(
            f"[{rec['turn']}] {rec['persona_id']}: {rec['question'][:90]}\n     → {str(reply or rec['error'])[:200]}"
            + (f"  ({rec['note']})" if rec.get("note") else "")
        )

    async def run() -> int:
        async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=60, max_attempts=1) as wc:

            async def ask(pid: str, q: str):
                try:
                    ans = await wc.call("ask_person", {"persona_id": pid, "question": q[:500]})
                except WorldError as e:
                    return None, str(e)
                except Exception as e:
                    return None, f"{type(e).__name__}: {str(e)[:200]}"
                if isinstance(ans, dict) and ans.get("ok") is False:
                    return None, json.dumps(ans.get("error") or ans, default=str)
                if isinstance(ans, dict) and isinstance(ans.get("data"), dict):
                    ans = ans["data"]
                return ans, None

            return await interview(ask, queues, _people(view), budget, record)

    n = asyncio.run(run())
    _render_md(Path(conv))
    print(f"resumed discovery: {n} more answers → {conv}")


if __name__ == "__main__":
    main()
