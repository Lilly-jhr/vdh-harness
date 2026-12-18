"""Rehearse the mold stage on a past order's evidence (no Sim Hours run needed).

    uv run python scripts/rehearse_mold.py <order_dir> <conversation.jsonl> [--model opus]

Uses a plain local ``claude -p`` runner (not the jailed builder adapter: the mold writer never sees checks).
Writes the mold workspace under the scratch dir given by --out (default: <order_dir>/moldws-rehearsal).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness.stages.mold_stage import prepare_workspace, render_mold_md, run_mold_stage  # noqa: E402


async def local_claude(ws: Path, prompt: str, *, model: str, max_turns: int, timeout_s: float, purpose: str) -> dict:
    t0 = time.monotonic()
    cmd = [
        "claude",
        "-p",
        prompt,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--output-format",
        "json",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read",
        "Write",
        "Edit",
        "Glob",
        "Grep",
        "Bash(python3 check_mold.py)",
        "Bash(python3 check_mold.py:*)",
        "--disallowedTools",
        "WebFetch",
        "WebSearch",
    ]
    p = await asyncio.create_subprocess_exec(
        *cmd, cwd=ws, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout_s)
    except TimeoutError:
        p.kill()
        return {"ok": False, "error": "timeout", "purpose": purpose}
    try:
        res = json.loads(out.decode() or "{}")
    except ValueError:
        res = {"raw": out.decode()[-500:]}
    return {
        "ok": p.returncode == 0,
        "purpose": purpose,
        "cost_usd": res.get("total_cost_usd"),
        "num_turns": res.get("num_turns"),
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "usage": res.get("usage"),
        "result_text": str(res.get("result", ""))[:500],
        "error": err.decode()[-300:],
    }


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("order_dir")
    ap.add_argument("conversation")
    ap.add_argument("--model", default="opus")
    ap.add_argument("--out")
    a = ap.parse_args()
    od = Path(a.order_dir)
    ws = Path(a.out) if a.out else od / "moldws-rehearsal"
    meta = {
        "order_id": "halden-order-1",
        "kind": "new_product",
        "sim_run_id": od.name.split("__")[0],
        "product_id": "rehearsal-halden-trail",
        "client_name": "Halden Trail",
        "version": "1.0.0",
        "received_at": "2026-12-16T16:14:39Z",
        "virtual_now": "2026-12-13T23:00:00Z",
    }
    req = (
        "We sell outdoor gear online and get about 400 return and refund requests a week. We want software that "
        "reads each request, checks the order, applies our returns policy, refunds or offers credit or an exchange,"
        " asks the customer when something is missing, and passes the odd ones to my team. Any refund over our "
        "approval limit needs one of us to approve it in our team chat first. Every decision should say which part"
        " of the policy it rests on. We measure success by how many routine tickets close without my team touching"
        " them, with zero refunds that break the policy."
    )
    prepare_workspace(ws, order=meta, order_dir=od, conversation=Path(a.conversation), request_text=req)
    res = await run_mold_stage(ws, local_claude, model=a.model)
    print(
        json.dumps(
            {"rounds": res.rounds, "ok": res.mold is not None, "errors": res.errors[:10], "runs": res.runs},
            indent=1,
            default=str,
        )
    )
    if res.mold is not None:
        (ws / "mold" / "MOLD.md").write_text(render_mold_md(res.mold))
        print("rules:", res.mold.active_rule_ids(), "defaults:", [d.id for d in res.mold.defaults])
    return 0 if res.mold is not None else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
