"""Live smoke for product-repo plumbing (SIDE EFFECTS: GitHub writes; run from the repo root with .env).

    uv run python scripts/gitops_smoke.py [--backend github|local] [--claude] [--checks]

* creates (or reuses) the PRIVATE repo ``<GH_ORG>/rehearsal-gitops-smoke`` as the harness app (it is
  kept, never deleted), opens an issue, commits as the bot with Issue/Harness-Run/Stage-Run trailers,
  pushes, and reads the commit back through the API
* ``--claude``: the commit is made by one tiny jailed Claude Code session (haiku), recorded as a
  stage run in a scratch ledger (never the repo ``ledger/``)
* ``--checks``: pushes one smoke file to ``GH_CHECKS_REPO`` under ``smoke/`` as the examiner app

Prints no tokens or keys.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness.config import get_settings
from harness.gitops.checks_repo import checks_repo_from_settings, publish_checks
from harness.gitops.github_app import git
from harness.gitops.products import backend_from_settings, ensure_product_repo
from harness.jsonutil import new_id
from harness.ledger.stages import stage_run, verify_ledger


async def main(a: argparse.Namespace) -> int:
    os.environ["VDH_GIT_BACKEND"] = a.backend
    s = get_settings()
    backend = backend_from_settings(s)
    repo = ensure_product_repo(
        "gitops-smoke", rehearsal=True, backend=backend, description="VDH gitops smoke (rehearsal); kept on purpose"
    )
    print(f"repo   {repo.url}  (backend {backend.name}, ws {repo.ws})")
    issue = repo.open_issue(
        "Smoke: harness gitops plumbing", "Opened by scripts/gitops_smoke.py: issue, commit with trailers, push.", []
    )
    print(f"issue  {issue.ref} {issue.url or ''}")
    hr = new_id("hr")
    led = Path(tempfile.mkdtemp(prefix="vdh-smoke-ledger-"))
    async with stage_run("experiment", harness_run_id=hr, product_id="gitops-smoke", ledger=led) as sr:
        if a.claude:
            from harness.routing.adapters.claude_code import run_claude

            out = await run_claude(
                repo.ws,
                "Append one line 'smoke ok' to SMOKE.md (create it if missing). Reply DONE.",
                model="haiku",
                max_turns=4,
                timeout_s=240,
                purpose="smoke",
                stage_ctx=sr,
            )
            print(f"claude ok={out['ok']} cost={out['cost_usd']} ({out['cost_basis']}) turns={out['num_turns']}")
        else:
            with (repo.ws / "SMOKE.md").open("a") as fh:
                fh.write(f"smoke {hr}\n")
        sha = repo.commit("chore: gitops smoke", issue_ref=issue.ref, harness_run_id=hr, stage_run_id=sr.stage_run_id)
        sr.commit_sha, sr.issue_ref = sha, issue.ref
        repo.push()
    print(f"commit {sha} {repo.commit_url(sha) or ''}")
    if backend.name == "github":
        app = backend.app  # type: ignore[attr-defined]
        c = app.request("GET", f"/repos/{app.org}/{repo.name}/commits/{sha}")
        msg = c["commit"]["message"]
        print(
            f"author {c['commit']['author']['name']}; trailers ok: "
            f"{all(t in msg for t in ('Issue: #', 'Harness-Run: hr_', 'Stage-Run: sr_'))}"
        )
        print(f"private {app.request('GET', f'/repos/{app.org}/{repo.name}')['private']}")
        tok = app.token()
        leaked = any(tok in f.read_text(errors="ignore") for f in (repo.ws / ".git").rglob("*") if f.is_file())
        print(f"token under .git: {leaked}")
    chk = verify_ledger(led)
    row = json.loads((led / "stage_runs.jsonl").read_text())
    print(f"ledger ok={chk.ok} {chk.problems or ''} stage cost={row['cost_usd']}")
    if a.checks:
        f = led / "smoke_check.json"
        f.write_text(json.dumps({"smoke": True, "note": "gitops smoke; not a holdout check"}))
        cr = checks_repo_from_settings(s)
        res = publish_checks("gitops-smoke", [f], subdir="smoke", repo=cr, message="smoke: examiner identity push")
        author = git(["log", "-1", "--format=%an"], cr.clone_dir).stdout.strip()
        print(f"checks {res.mode} {res.remote} {res.commit_sha} {res.files} author={author}")
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--backend", choices=["github", "local"], default="github")
    p.add_argument("--claude", action="store_true")
    p.add_argument("--checks", action="store_true")
    sys.exit(asyncio.run(main(p.parse_args())))
