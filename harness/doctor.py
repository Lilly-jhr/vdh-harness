"""``vdh doctor``: readiness checks (PLAN.md P0.4, P0.6, P7.1 pre-flight).

Each check prints ``OK``/``FAIL``/``WARN`` lines and returns ``True`` when nothing failed.
Checks with side effects (``github``, ``models --live``) say so up front.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from harness.config import Settings
from harness.jsonutil import iso, new_id, utcnow
from harness.ledger.writer import Ledger
from harness.routing.config import load_routing
from harness.routing.prices import load_prices
from harness.routing.providers import Providers, to_model_call


def _p(status: str, msg: str) -> None:
    print(f"[{status:4}] {msg}")


def check_config(s: Settings) -> bool:
    ok = True
    _p("INFO", f"profile={s.vdh_profile} workdir={s.workdir}")
    for purpose in ("serve",) + (("sandbox",) if s.vdh_profile == "sandbox" else ()):
        probs = s.problems_for(purpose)  # type: ignore[arg-type]
        for pr in probs:
            _p("FAIL", f"{purpose}: {pr}")
        ok &= not probs
    if s.vdh_profile == "local":
        for pr in s.problems_for("github"):
            _p("WARN", f"github: {pr} (needed before the first product repo)")
    routing = load_routing()
    for pr in routing.problems(s.vdh_profile):
        _p("WARN", f"routing: {pr}")
    load_prices()  # raises if a row has no source
    _p("OK", f"routing.yaml v{routing.version} @{routing.sha}, prices.yaml loaded")
    for tool in ("git", "bwrap", "claude", "cloudflared", "podman"):
        found = shutil.which(tool)
        need = tool in ("git",) or (tool in ("bwrap", "claude", "cloudflared") and s.vdh_profile == "local")
        _p("OK" if found else ("FAIL" if need else "WARN"), f"{tool}: {found or 'not found'}")
        ok &= bool(found) or not need
    try:
        sync = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        _p("OK" if sync == "yes" else "WARN", f"clock NTP synchronized: {sync or 'unknown'} (Friday cutoff guard)")
    except (OSError, subprocess.TimeoutExpired):
        _p("WARN", "timedatectl unavailable; cannot confirm NTP sync")
    return ok


def check_models(s: Settings, live: bool, ledger_dir: Path) -> bool:
    """List models per configured provider; with --live, make one tiny call per route and record it."""
    routing, prices = load_routing(), load_prices()
    prov = Providers(s, routing, prices)
    ok = True
    seen: set[str] = set()
    for route in routing.profiles[s.vdh_profile].values():
        for r in (route, route.fallback):
            if r is None or r.provider in seen or r.provider == "order_gateway":
                continue
            seen.add(r.provider)
            try:
                models = prov.list_models(r.provider)
                _p("OK", f"{r.provider}: {len(models)} models, e.g. {', '.join(models[:6])}")
            except Exception as e:
                _p("WARN", f"{r.provider}: cannot list models ({e})")
    if not live:
        _p("INFO", "pass --live to make one tiny paid/free call per route (recorded in the ledger)")
        return ok
    ledger = Ledger(ledger_dir)
    for key, route in routing.profiles[s.vdh_profile].items():
        if not route.model or route.provider == "order_gateway":
            _p("WARN", f"{key}: skipped (model not pinned or order-scoped gateway)")
            continue
        res = prov.complete(route.provider, route.model, "Reply with the single word OK.", max_tokens=64)
        row = to_model_call(res, prices, scope="doctor", harness=route.harness)
        ledger.append(row)
        status = "OK" if res.ok else "FAIL"
        ok &= res.ok
        _p(
            status,
            f"{key}: {route.provider}/{route.model} {res.latency_ms}ms in={res.tokens_in} "
            f"out={res.tokens_out} cost={row.cost_usd} ({row.cost_basis}) {res.error or ''}",
        )
    return ok


def check_github(s: Settings, *, post_submission: bool = False) -> bool:
    """SIDE EFFECTS: creates, pushes to and deletes a throwaway repo in the org."""
    from harness.gitops.github_app import GitHubApp, commit_env, git

    probs = s.problems_for("github")
    if probs:
        for pr in probs:
            _p("FAIL", pr)
        return False
    app = GitHubApp(s.gh_app_id, s.gh_app_private_key_path, s.gh_org)  # type: ignore[arg-type]
    _p("OK", f"app slug={app.slug} installation={app.installation_id()}")
    ident = app.identity()
    _p("OK", f"bot identity {ident.name} <{ident.email}>")
    name = f"vdh-smoke-{utcnow().strftime('%Y%m%d%H%M%S')}"
    app.create_repo(name, description="VDH doctor smoke test (auto-deleted)")
    _p("OK", f"created {s.gh_org}/{name}")
    try:
        issue = app.create_issue(name, "Smoke: harness identity", "Opened by `vdh doctor github`.")
        _p("OK", f"issue #{issue['number']} by {issue['user']['login']}")
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            git(["init", "-q", "-b", "main"], wd)
            (wd / "README.md").write_text(f"smoke {iso(utcnow())}\n")
            git(["add", "README.md"], wd)
            msg = (
                f"chore: smoke commit\n\nIssue: #{issue['number']}\nHarness-Run: {new_id('hr')}\n"
                f"Stage-Run: {new_id('sr')}\n"
            )
            git(["commit", "-q", "-m", msg], wd, env=commit_env(ident))
            git(["push", "-q", app.https_url(name), "main"], wd, token=app.token())
            sha = git(["rev-parse", "HEAD"], wd).stdout.strip()
            tok = app.token()
            leaked = any(tok in f.read_text(errors="ignore") for f in (wd / ".git").rglob("*") if f.is_file())
        c = app.request("GET", f"/repos/{s.gh_org}/{name}/commits/{sha}")
        _p(
            "OK" if not leaked else "FAIL",
            f"pushed {sha[:10]} author={c['commit']['author']['name']}; token found under .git/: {leaked}",
        )
        return (not leaked) & _check_examiner_isolation(s, app, post_submission=post_submission)
    finally:
        try:
            app.delete_repo(name)
            _p("OK", f"deleted {s.gh_org}/{name}")
        except Exception as e:
            _p("WARN", f"could not delete {name} ({e}); delete it by hand")


def examiner_app_for(s: Settings):
    """The examiner's GitHub App, scoped to the checks repo (which may be owned outside GH_ORG). None if unset."""
    from harness.gitops.github_app import GitHubApp

    if not (s.gh_examiner_app_id and s.gh_examiner_private_key_path):
        return None
    owner, repo = s.checks_repo_ref()
    return GitHubApp(s.gh_examiner_app_id, s.gh_examiner_private_key_path, owner, installation_repo=(owner, repo))


IsolationVerdict = Literal["verified", "breach", "unverified", "public_after_submission"]
PASSING_VERDICTS = ("verified", "public_after_submission")
EVIDENCE_DIR = Path(__file__).resolve().parents[1] / "runs" / "isolation"


def record_isolation(evidence_dir: Path, full: str, verdict: str, lines: list[tuple[str, str]], mode: str) -> Path:
    """Persist one isolation check as evidence (runs/isolation/<UTC>-<verdict>.json), cited from CLAIMS.md."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    at = utcnow()
    path = evidence_dir / f"{at.strftime('%Y%m%dT%H%M%S%fZ')}-{verdict}.json"
    path.write_text(
        json.dumps(
            {
                "at": iso(at),
                "checks_repo": full,
                "mode": mode,
                "verdict": verdict,
                "lines": [{"status": st, "message": m} for st, m in lines],
            },
            indent=2,
        )
        + "\n"
    )
    return path


def latest_verified(evidence_dir: Path, full: str) -> dict | None:
    """Most recent saved ``verified`` record for this checks repo, with its file name, or None."""
    best = None
    for f in sorted(evidence_dir.glob("*-verified.json")):
        try:
            rec = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if rec.get("verdict") == "verified" and str(rec.get("checks_repo", "")).lower() == full.lower():
            best = {**rec, "file": f.name}
    return best


def isolation_verdict(
    owner: str,
    repo: str,
    harness_app,
    examiner_app,
    *,
    post_submission: bool = False,
    prior_verified: dict | None = None,
) -> tuple[IsolationVerdict, list[tuple[str, str]]]:
    """Holdout isolation on GitHub (PLAN.md D6.1).

    Proven only when the examiner app can read ``owner/repo`` and it is private, and the harness app then gets
    403/404 on the same repo. A harness 404 alone proves nothing: it also happens when the repo name is wrong.
    So without a confirmed repo the result is ``unverified``, never OK.

    ``post_submission``: once the runs are submitted, the checks repo may be made public for graders. A
    public repo is readable by every token, so build-time isolation can no longer be re-proven through the
    API. The result is ``public_after_submission`` only if ``prior_verified`` (a saved ``verified`` record
    from before publication) exists; otherwise it is ``unverified``. Without the flag, a public checks
    repo is a ``breach``.
    """
    from harness.gitops.github_app import GitHubError

    full = f"{owner}/{repo}"
    path = f"/repos/{owner}/{repo}"
    lines: list[tuple[str, str]] = []
    if examiner_app is None:
        lines.append(
            (
                "WARN",
                f"isolation UNVERIFIED: examiner app not configured (GH_EXAMINER_APP_ID / "
                f"GH_EXAMINER_PRIVATE_KEY_PATH), so nothing confirms {full} exists",
            )
        )
        return "unverified", lines
    try:
        meta = examiner_app.request("GET", path)
    except (GitHubError, OSError, ValueError) as e:
        lines.append(
            (
                "FAIL",
                f"examiner app cannot read {full} ({str(e)[:120]}); isolation UNVERIFIED: is "
                f"the examiner installed on that repo only?",
            )
        )
        return "unverified", lines
    if str(meta.get("full_name", "")).lower() != full.lower():
        lines.append(("FAIL", f"examiner read {meta.get('full_name')!r}, expected {full!r}; isolation UNVERIFIED"))
        return "unverified", lines
    if not meta.get("private", False):
        if not post_submission:
            lines.append(("FAIL", f"{full} is PUBLIC: anyone, builders included, can read the holdout checks"))
            return "breach", lines
        if prior_verified is None:
            lines.append(
                (
                    "FAIL",
                    f"{full} is public and no pre-submission 'verified' isolation record exists in "
                    "runs/isolation/: build-time isolation is UNVERIFIED",
                )
            )
            return "unverified", lines
        lines.append(
            (
                "OK",
                f"{full} is public after submission (expected); build-time isolation evidence: "
                f"runs/isolation/{prior_verified['file']} (verified at {prior_verified['at']})",
            )
        )
        return "public_after_submission", lines
    lines.append(("OK", f"examiner app can read private {full}"))
    try:
        harness_app.request("GET", path)
    except GitHubError as e:
        if e.status in (403, 404):
            lines.append(("OK", f"harness app gets {e.status} on {full}: isolation verified"))
            return "verified", lines
        lines.append(("WARN", f"harness probe on {full} failed with {e.status}: isolation UNVERIFIED ({str(e)[:80]})"))
        return "unverified", lines
    except (OSError, ValueError) as e:
        lines.append(("WARN", f"harness probe on {full} errored: isolation UNVERIFIED ({e})"))
        return "unverified", lines
    lines.append(("FAIL", f"harness app CAN read {full}: move the checks repo outside its installation"))
    return "breach", lines


def _check_examiner_isolation(
    s: Settings, harness_app, *, post_submission: bool = False, evidence_dir: Path = EVIDENCE_DIR
) -> bool:
    owner, repo = s.checks_repo_ref()
    full = f"{owner}/{repo}"
    verdict, lines = isolation_verdict(
        owner,
        repo,
        harness_app,
        examiner_app_for(s),
        post_submission=post_submission,
        prior_verified=latest_verified(evidence_dir, full) if post_submission else None,
    )
    for status, msg in lines:
        _p(status, msg)
    rec = record_isolation(evidence_dir, full, verdict, lines, "post_submission" if post_submission else "build")
    _p("INFO", f"isolation evidence written to {rec}")
    return verdict in PASSING_VERDICTS


def check_isolation(s: Settings, *, post_submission: bool = False) -> bool:
    """Read-only isolation check (no smoke repo): examiner reads the checks repo; harness must not."""
    from harness.gitops.github_app import GitHubApp

    probs = s.problems_for("github")
    if probs:
        for pr in probs:
            _p("FAIL", pr)
        return False
    harness_app = GitHubApp(s.gh_app_id, s.gh_app_private_key_path, s.gh_org)  # type: ignore[arg-type]
    return _check_examiner_isolation(s, harness_app, post_submission=post_submission)
