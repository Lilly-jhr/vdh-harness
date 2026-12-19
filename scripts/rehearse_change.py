"""Rehearse a change order on a product built earlier, offline (no Sim Hours run):

    uv run python scripts/rehearse_change.py --pid halden-trail-r3 \\
        --text "Our holiday returns policy starts now. ..." --effective 2026-12-14T20:00:00Z

Runs the same steps as the live kernel change path (harness/orders/service.py ``_run_change_kernel``):
classify the change against the live params → dated rule set in the mold → fast path commit (new
numbers) → when the change needs code, the full path (jailed builder ∥ examiner → gate) on the next
version. Deploying and reporting to Sim Hours are left out. Works on the ``rehearsal-<pid>`` repo
(private) and writes stage runs to the ledger under a ``rehearsal-`` harness run id.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def ctx_seed(a: argparse.Namespace) -> dict[str, str]:
    return {"order_id": a.order_id, "sim_run_id": "rehearsal", "product_id": a.pid}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", required=True)
    ap.add_argument("--text", required=True, help="the change order text")
    ap.add_argument("--effective", required=True, help="the change order's virtual_now (ISO)")
    ap.add_argument("--from-version", default="1.0.0")
    ap.add_argument("--examine-model", default="qwen3.6-plus")
    ap.add_argument("--order-id", default="change-1")
    ap.add_argument(
        "--seed-from",
        help="WORKSPACE@REF: start a fresh rehearsal product from another product's commit (its files and checks)",
    )
    a = ap.parse_args()

    from harness.config import Settings
    from harness.frontdoor.server import _llm_env

    s = Settings()
    if s.dashscope_api_key is None or not s.dashscope_base_url:
        print("DashScope is not configured in .env")
        return 2
    os.environ.setdefault("VDH_EXAMINE_BASE_URL", s.dashscope_base_url)
    os.environ.setdefault("VDH_EXAMINE_API_KEY", s.dashscope_api_key.get_secret_value())
    os.environ["VDH_EXAMINE_MODEL"] = a.examine_model

    from harness.orders.service import _gate_line, next_minor
    from harness.stages.change import classify_change
    from harness.stages.pipeline import change_full, update_mold_for_change
    from harness.stages.services import default_routing, make_examiner, make_gate, make_services

    run_id = "rehearsal-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    svc = make_services(
        harness_run_id=run_id, rehearsal=True, routing=default_routing(), examine=make_examiner(), gate=make_gate()
    )
    t0 = time.monotonic()

    def say(msg: str) -> None:
        print(f"[{time.monotonic() - t0:6.0f}s] {msg}", flush=True)

    repo = await svc.repo_for(a.pid)
    ws = repo.workspace
    if a.seed_from and not (ws / "app" / "domain" / "params.json").is_file():
        import shutil
        import subprocess

        src, ref = a.seed_from.rsplit("@", 1)
        tar = subprocess.run(["git", "-C", src, "archive", ref], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(ws)], input=tar, check=True)
        work = Path(os.environ.get("SIMHOURS_WORKDIR", str(Path.home() / ".vdh" / "work")))
        src_pid = Path(src).parent.name
        if (work / "examiner" / src_pid).is_dir() and not (work / "examiner" / a.pid).exists():
            shutil.copytree(work / "examiner" / src_pid, work / "examiner" / a.pid)
        async with svc.stage("scaffold", **ctx_seed(a), product_version=a.from_version, model=None) as st:
            seed_issue = await repo.issue(
                f"Seed {a.from_version} from {src_pid}@{ref}", "Rehearsal starting point.", []
            )
            sha = await repo.commit(
                f"Seed {a.from_version} from {src_pid}@{ref}", issue_ref=seed_issue, stage_run_id=st.id
            )
        say(f"seeded from {src_pid}@{ref}: {sha}")
    params = json.loads((ws / "app" / "domain" / "params.json").read_text())
    env = _llm_env(s)
    ctx = {"order_id": a.order_id, "sim_run_id": "rehearsal", "product_id": a.pid}

    say(f"classify with {env.get('VDH_LLM_MODEL')}")
    async with svc.stage(
        "change.classify", **ctx, product_version=a.from_version, model=env.get("VDH_LLM_MODEL")
    ) as st:
        plan, usage = await classify_change(
            a.text,
            params,
            base_url=env.get("VDH_LLM_BASE_URL", ""),
            api_key=env.get("VDH_LLM_API_KEY", ""),
            model=env.get("VDH_LLM_MODEL", ""),
        )
        st.add_call(usage)
        st.note(f"changes {plan.changes}; needs_code={plan.needs_code}; {plan.new_logic or plan.rejected}")
    say(f"plan: changes={plan.changes}")
    say(f"plan: needs_code={plan.needs_code} new_logic={plan.new_logic} rejected={plan.rejected}")

    version = next_minor(a.from_version)
    mold = update_mold_for_change(
        ws,
        order_id=a.order_id,
        sim_run_id="rehearsal",
        text=a.text,
        effective_from=a.effective,
        changes=plan.changes,
        version=version,
        new_logic=plan.new_logic if plan.needs_code else [],
    )
    async with svc.stage("change.fast", **ctx, product_version=version, model=None) as st:
        issue = await repo.issue(
            f"Change {a.order_id}: {plan.summary or a.text[:80]}",
            f"Change order text:\n\n> {a.text}\n\nParams: {plan.changes}\nNeeds code: {plan.new_logic or 'no'}",
            ["change"],
        )
        from harness.mold.params import write_params
        from harness.stages.implement import _changelog_md, render_mold_md

        write_params(mold, ws / "app" / "domain" / "params.json")
        (ws / "mold" / "mold.json").write_text(mold.model_dump_json(indent=1, by_alias=True, exclude_none=True) + "\n")
        (ws / "mold" / "MOLD.md").write_text(render_mold_md(mold) + _changelog_md(mold))
        sha = await repo.commit(
            f"Change {version}: new rule set from {a.effective} ({plan.summary})"[:200],
            issue_ref=issue,
            stage_run_id=st.id,
        )
        st.set_commit(sha, issue)
    await repo.push()
    say(f"fast path {version} committed {sha[:10] if sha else sha} (would go live here)")
    if not plan.needs_code:
        say("no code needed: done")
        return 0

    full_version = next_minor(version)
    say(f"full path {full_version}: builder for {plan.new_logic}")

    async def early_ready(v: str, sha: str | None, gate: dict) -> bool:
        say(f"EARLY: {v} at {sha[:10] if sha else sha} would go live and be reported here; {_gate_line(gate)}")
        return True

    res = await change_full(
        svc,
        order_id=a.order_id,
        sim_run_id="rehearsal",
        product_id=a.pid,
        mold=mold,
        repo=repo,
        issue=issue,
        version=full_version,
        on_ready=early_ready,
        later_version=f"{full_version}+later",
    )
    say(
        f"full path done (early switch: {res.early}; final gate version {res.version}): "
        f"commit {res.commit_sha} release_dir={res.release_dir}"
    )
    say(_gate_line(res.gate))
    for n in res.notes:
        say(f"note: {n}")
    return 0 if res.release_dir else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
