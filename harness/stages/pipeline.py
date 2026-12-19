"""The build pipeline for a new product and for a change order (PLAN.md D5), with injected services.

new product:  mold → repo + issue → scaffold → [implement ∥ examine] → gate → (≤3 loops) → release
change order: fast path (numbers only: a new dated rule set in params.json, live in seconds)
              → full path when the change needs code: mold patch → implement.change → examine → gate

Services are injected (``Services``) so the pipeline is testable without GitHub, Claude Code or a model:
``claude`` runs a coding/analysis agent in a workspace; ``repo`` makes the product repo, issues and
commits; ``stage`` records ledger rows; ``examiner`` writes hidden checks; ``gate`` judges a release.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from harness.mold.models import Mold
from harness.stages import implement as impl
from harness.stages.mold_stage import prepare_workspace, run_mold_stage

log = logging.getLogger("vdh.stages.pipeline")
MAX_BUILD_LOOPS = 3
MAX_CHANGE_LOOPS = 2


class Repo(Protocol):
    url: str | None
    workspace: Path

    async def issue(self, title: str, body: str, labels: list[str] | None = None) -> str: ...
    async def commit(self, message: str, *, issue_ref: str, stage_run_id: str) -> str | None: ...
    async def push(self) -> None: ...


@dataclass
class Services:
    claude: Callable[..., Awaitable[dict[str, Any]]]  # (ws, prompt, *, model, max_turns, timeout_s, purpose) -> run
    repo_for: Callable[[str], Awaitable[Repo]]  # product_id -> Repo
    stage: Callable[..., Any]  # stage(name, **ctx) -> async context manager yielding a StageRun-like object
    examine: Callable[..., Awaitable[dict[str, Any]]]  # (mold_path, product_id, out_dir, ...) -> {"checks": [...]}
    gate: Callable[..., Awaitable[dict[str, Any]]]  # (release_dir, checks_dir, mold) -> {"passed", "feedback", ...}
    routing: dict[str, dict[str, Any]] = field(default_factory=dict)  # stage -> {"model":..., "max_turns":...}
    harness_run_id: str = ""
    spent: dict[str, Decimal] = field(default_factory=dict)  # order id -> recorded model cost so far (USD)
    max_order_usd: Decimal | None = None  # spend cap per order: past it, the current attempt is the last

    def over_budget(self, order_id: str) -> bool:
        return self.max_order_usd is not None and self.spent.get(order_id, Decimal(0)) >= self.max_order_usd


@dataclass
class BuildResult:
    ok: bool
    version: str
    commit_sha: str | None
    repo_url: str | None
    release_dir: Path | None
    gate: dict[str, Any] | None
    notes: list[str] = field(default_factory=list)
    early: bool = False  # change path: ``version`` went live before the full re-examination


def _route(svc: Services, stage: str, default_model: str, default_turns: int = 40) -> tuple[str, int]:
    r = svc.routing.get(stage) or {}
    return str(r.get("model") or default_model), int(r.get("max_turns") or default_turns)


async def build_new(
    svc: Services,
    *,
    order_id: str,
    sim_run_id: str,
    product_id: str,
    order_dir: Path,
    conversation: Path,
    request_text: str,
    order_meta: dict[str, Any],
    version: str = "1.0.0",
    samples: list[dict] | None = None,
    timezone: str | None = None,
    on_status: Callable[[str, str], Awaitable[None]] | None = None,
    seed: Path | None = None,
    prior_conversations: list[Path] | None = None,
    feedback: list[Path] | None = None,
) -> BuildResult:
    async def status(stage: str, note: str) -> None:
        if on_status:
            await on_status(stage, note)

    ctx = {"order_id": order_id, "sim_run_id": sim_run_id, "product_id": product_id, "product_version": version}

    # ---- mold ------------------------------------------------------------------------------------
    reused = _reusable_mold(order_dir / "mold.json", product_id)
    if reused is not None:  # a restart mid-build (or a rehearsal) keeps the mold it already paid for
        await status("mold", "reusing the mold already written for this order")
        mold: Mold = reused
    else:
        await status("mold", "writing the mold from the conversation")
        mws = order_dir / "moldws"
        prepare_workspace(
            mws,
            order=order_meta,
            order_dir=order_dir,
            conversation=conversation,
            request_text=request_text,
            prior_conversations=prior_conversations,
        )
        model, turns = _route(svc, "mold", "opus", 60)
        async with svc.stage("mold", **ctx, model=model) as st:
            mres = await run_mold_stage(mws, svc.claude, model=model, max_turns=turns)
            st.add_runs(mres.runs)
            st.note(f"{mres.rounds} round(s); {len(mres.errors)} open issue(s)")
            if mres.mold is None:
                st.fail("; ".join(mres.errors)[:500])
                return BuildResult(False, version, None, None, None, None, [f"mold failed: {mres.errors[:3]}"])
        mold = mres.mold
        (order_dir / "mold.json").write_text((mres.path or mws / "mold" / "mold.json").read_text(encoding="utf-8"))

    if _fill_samples(mold, samples):  # real response shapes for the builder and the examiner
        (order_dir / "mold.json").write_text(mold.model_dump_json(indent=1, exclude_none=False), encoding="utf-8")

    # ---- repo + scaffold --------------------------------------------------------------------------
    await status("scaffold", "creating the product repo")
    repo = await svc.repo_for(product_id)
    tools = json.loads((order_dir / "tools.json").read_text()) if (order_dir / "tools.json").is_file() else []
    async with svc.stage("scaffold", **ctx, model=None) as st:
        issue = await repo.issue(
            f"Build {version} from the mold ({len(mold.active_rule_ids())} rules)",
            _issue_body(mold, order_id, sim_run_id),
            ["build"],
        )
        impl.scaffold(repo.workspace, mold, tools=tools, samples=samples, timezone=timezone)
        sha = await repo.commit(f"Scaffold {version}: kernel, mold and params", issue_ref=issue, stage_run_id=st.id)
        st.set_commit(sha, issue)
        seeded = _seed_domain(repo.workspace, seed) if seed is not None else []
        if seeded:
            sha = await repo.commit(
                f"Seed domain code and tests from {seed.parent.name} (client memory: this client's live product)",
                issue_ref=issue,
                stage_run_id=st.id,
            )
            st.set_commit(sha, issue)
            st.note(f"client memory: seeded {len(seeded)} file(s) from {seed.parent.name}")
        fed = _write_feedback(repo.workspace, feedback or [])
        if fed:
            sha = await repo.commit(
                f"Debrief feedback from {fed} earlier run(s) of this client (FEEDBACK.md)",
                issue_ref=issue,
                stage_run_id=st.id,
            )
            st.set_commit(sha, issue)
            st.note(f"client memory: FEEDBACK.md from {fed} debrief(s)")

    # ---- examine (in parallel with the first implement) --------------------------------------------
    checks_dir = Path(os.environ.get("SIMHOURS_WORKDIR", str(Path.home() / ".vdh" / "work"))) / "examiner" / product_id

    async def examine() -> dict[str, Any]:
        emodel, _ = _route(svc, "examine", "", 1)
        async with svc.stage("examine", **ctx, model=emodel) as est:
            out = await svc.examine(
                mold_path=order_dir / "mold.json",
                product_id=product_id,
                out_dir=checks_dir,
                conversation=conversation,
                tools=tools,
                samples=samples,
                stage=est,
            )
            est.note(f"{len(out.get('checks') or [])} checks")
            return out

    exam_task = asyncio.create_task(examine())

    # ---- implement ⇄ gate --------------------------------------------------------------------------
    gate_feedback: list[str] | None = None
    gate_res: dict[str, Any] | None = None
    sha = None
    for attempt in range(1, MAX_BUILD_LOOPS + 1):
        await status("implement", f"builder attempt {attempt}")
        bmodel, bturns = _route(svc, "implement", "sonnet", 40)
        async with svc.stage("implement", **ctx, model=bmodel, attempt=attempt) as st:
            guarded = impl.snapshot_protected(repo.workspace)
            prompt = impl.build_prompt(gate_feedback)
            if attempt == 1 and seeded:
                prompt += SEED_NOTE
            if attempt == 1 and fed:
                prompt += FEEDBACK_NOTE
            run = await svc.claude(
                repo.workspace,
                prompt,
                model=bmodel,
                max_turns=bturns,
                timeout_s=2400,
                purpose=f"implement {version} a{attempt}",
            )
            st.add_runs([run])
            _guard_builder(repo.workspace, guarded, st)
            vis = impl.run_visible_tests(repo.workspace)
            st.note(f"visible tests: {vis['summary']}")
            sha = await repo.commit(
                f"Implement {version} (attempt {attempt}): {vis['summary']}"[:200], issue_ref=issue, stage_run_id=st.id
            )
            st.set_commit(sha, issue)
        if not exam_task.done():
            await exam_task
        await status("gate", f"running hidden checks (attempt {attempt})")
        budget_stop = svc.over_budget(order_id)
        last = attempt == MAX_BUILD_LOOPS or budget_stop
        async with svc.stage("gate", **ctx, model=None, attempt=attempt) as st:
            gate_res = await svc.gate(
                release_dir=repo.workspace,
                checks_dir=checks_dir,
                mold=mold,
                stage=st,
                version=version,
                final=last,
            )
            st.note(_gate_note(gate_res))
            if budget_stop:
                st.note(f"order spend ${svc.spent.get(order_id)} reached the cap ${svc.max_order_usd}: last attempt")
            if not gate_res.get("passed"):
                st.fail(_gate_note(gate_res))
        if last or gate_res.get("clean", gate_res.get("passed")):
            break
        gate_feedback = list(gate_res.get("feedback") or [])
    await repo.push()
    return BuildResult(bool(gate_res and gate_res.get("passed")), version, sha, repo.url, repo.workspace, gate_res)


FEEDBACK_NOTE = """

Debrief feedback: FEEDBACK.md lists tickets that this client's previous product handled and that the
grader marked as a wrong outcome, with the ticket text, the records the app read and every call it made.
It does not say what the right outcome was. Before anything else, for each case: find the mold rule that
decides it, compare it with what the code does, and if the code breaks the rule, fix it and add a test that
replays that ticket (tests/test_feedback.py). If the mold's rules do not decide a case, leave the
behaviour as it is and say so in NOTES.md. The "Operator's reading" lines are a person's guess, not rules."""


def _write_feedback(ws: Path, files: list[Path]) -> int:
    parts = [f.read_text(encoding="utf-8") for f in sorted(files) if f.is_file()]
    if not parts:
        return 0
    (ws / "FEEDBACK.md").write_text("\n\n".join(parts), encoding="utf-8")
    return len(parts)


SEED_NOTE = """

Client memory: app/domain and tests/ already hold the domain code of this client's previous product, which
ran live against this client's real systems (see its tests, e.g. tests/test_operator_hotfix.py, for the
record shapes it met: ids, field names, money formats). Start from that code instead of from scratch: keep
everything that handles the live record shapes, and change it where this mold's rules or params differ
(params.json was rewritten from this mold; param names may have changed). Run the tests and keep them green."""


def _seed_domain(ws: Path, seed: Path) -> list[str]:
    """Copy the domain code and tests of a previous product's workspace into ``ws`` (params.json stays the
    new mold's). Returns the files copied."""
    copied: list[str] = []
    for sub, pattern in (("app/domain", "*.py"), ("tests", "*.py"), (".", "NOTES.md")):
        src_dir = seed / sub
        if not src_dir.is_dir():
            continue
        for src in sorted(src_dir.glob(pattern)):
            if src.name in ("params.json", "__init__.py") and sub != "tests":
                continue
            dst = ws / sub / src.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(f"{sub}/{src.name}")
    return copied


def _fill_samples(mold: Mold, samples: list[dict] | None) -> int:
    """Give every service tool without a sample response the first real one a practice read returned.
    The mold writer may leave them out; the examiner and the builder must not guess response shapes."""
    first: dict[str, tuple[int, Any]] = {}
    for smp in samples or []:
        resp = smp.get("response")
        name = smp.get("tool")
        if not name or resp in (None, {}, []):
            continue
        size = len(json.dumps(resp, default=str))  # the richest answer shows the most fields
        if name not in first or size > first[name][0]:
            first[name] = (size, {"args": smp.get("args") or {}, "response": resp})
    n = 0
    for svc_tool in mold.services:
        if svc_tool.sample_response in (None, {}, []) and svc_tool.tool in first:
            svc_tool.sample_response = first[svc_tool.tool][1]
            n += 1
    return n


def _reusable_mold(path: Path, product_id: str) -> Mold | None:
    if not path.is_file():
        return None
    try:
        m = Mold.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return m if m.product.product_id == product_id else None


def _gate_note(g: dict[str, Any] | None) -> str:
    if not g:
        return "no gate result"
    return (
        f"gate {'PASSED' if g.get('passed') else 'FAILED'}: {g.get('passed_checks', '?')}/"
        f"{g.get('total_checks', '?')} checks, mutation score {g.get('mutation_score', '?')}"
    )


def _guard_builder(ws: Path, guarded: dict[str, bytes], st: Any) -> None:
    """After every builder run: the kernel (money guard, dedupe, approvals) back from the template if
    touched, and params.json + mold/ back byte for byte, so a builder can never move a limit or a fee."""
    tampered = impl.kernel_intact(ws)
    if tampered:
        _restore_kernel(ws)
        st.note(f"builder edited kernel files {tampered[:5]}; restored")
    moved = impl.restore_protected(ws, guarded)
    if moved:
        st.note(f"builder edited protected files {moved[:5]}; restored")


def _restore_kernel(ws: Path) -> None:
    for rel in impl.KERNEL_FILES:
        src, dst = impl.KERNEL_TEMPLATE / rel, ws / rel
        if dst.exists():
            shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
        (
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
            if src.is_dir()
            else shutil.copy2(src, dst)
        )


def _issue_body(mold: Mold, order_id: str, sim_run_id: str) -> str:
    rules = "\n".join(f"- [ ] {r.id} {r.title}" for rs in mold.rule_sets for r in rs.rules if r.status == "active")
    defaults = "\n".join(f"- {d.id}: {d.decision} ({d.reason})" for d in mold.defaults) or "- none"
    return (
        f"Order `{order_id}` (Sim Hours run `{sim_run_id}`).\n\nBuild the domain code for every active rule in "
        f"`mold/mold.json`:\n\n{rules}\n\nDefaults decided by the factory (to confirm with the client):\n"
        f"{defaults}\n"
    )


def release_copy(ws: Path, dest: Path) -> Path:
    """The deployable copy of a workspace (what the supervisor runs): app/, params, no tests or .git."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        ws, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests", ".pytest_cache", "state.db*", "logs")
    )
    return dest


# ------------------------------------------------------------------ change orders ----------------------
def update_mold_for_change(
    ws: Path,
    *,
    order_id: str,
    sim_run_id: str,
    text: str,
    effective_from: str,
    changes: dict[str, Any],
    version: str,
    new_logic: list[str],
) -> Mold:
    """Append a dated rule set to the workspace mold: the latest rules with ``changes`` applied to their
    params, plus one rule per part of the change that needs code. Written back to mold/mold.json."""
    from datetime import datetime

    path = ws / "mold" / "mold.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    sets = data["rule_sets"]
    base = json.loads(json.dumps(sets[-1]))
    n = len(sets) + 1
    base["id"] = f"rules-v{n}"
    base["effective_from"] = effective_from
    quote = text.strip()[:300]
    base["source"] = [{"kind": "request", "ref": order_id, "quote": quote}]
    base.pop("default", None)
    placed: set[str] = set()
    changed: list[dict[str, Any]] = []
    for rule in base["rules"]:
        for name, p in (rule.get("params") or {}).items():
            if name in changes and p.get("value") != changes[name]:
                changed.append({"id": f"{rule['id']}.{name}", "before": p.get("value"), "after": changes[name]})
                p["value"] = changes[name]
                placed.add(name)
    for name, val in changes.items():
        if name in placed:
            continue
        target = (
            next((r for r in base["rules"] if r.get("kind") == "approval" and "limit" in name), None)
            or base["rules"][0]
        )
        target.setdefault("params", {})[name] = {"value": val, "type": "cents" if name.endswith("_cents") else "int"}
        changed.append({"id": f"{target['id']}.{name}", "before": None, "after": val})
    for i, part in enumerate(new_logic, 1):
        base["rules"].append(
            {
                "id": f"CHG{n}-{i}",
                "title": part[:80],
                "text": f"{part} (change order: {quote})",
                "kind": "other",
                "precedence": 40,
                "source": [{"kind": "request", "ref": order_id, "quote": quote}],
            }
        )
    sets.append(base)
    prev = data["product"]["version"]
    data["product"]["parent_version"] = prev
    data["product"]["version"] = version
    data["orders"].append(
        {
            "order_id": order_id,
            "kind": "change",
            "sim_run_id": sim_run_id,
            "received_at": datetime.now().astimezone().isoformat(),
            "virtual_now": effective_from,
            "request_text": text,
        }
    )
    data.setdefault("changelog", []).append(
        {
            "version": version,
            "order_id": order_id,
            "summary": quote[:200],
            "rules_added": [f"CHG{n}-{i}" for i in range(1, len(new_logic) + 1)],
            "rules_changed": changed,
            "effective_from": effective_from,
        }
    )
    mold = Mold.model_validate(data)
    path.write_text(mold.model_dump_json(indent=1, by_alias=True, exclude_none=True) + "\n", encoding="utf-8")
    return mold


async def change_full(
    svc: Services,
    *,
    order_id: str,
    sim_run_id: str,
    product_id: str,
    mold: Mold,
    repo: Repo,
    issue: str,
    version: str,
    on_ready: Callable[[str, str | None, dict[str, Any]], Awaitable[bool]] | None = None,
    later_version: str | None = None,
) -> BuildResult:
    """Code for the parts of a change the params cannot express.

    With ``on_ready``, the first build is gated at once against the checks that already exist (a snapshot
    taken before the examiner re-writes the changed rules' checks; no mutation run) and, unless that gate
    finds money unsafe, handed to ``on_ready(version, sha, gate)`` to go live: a shift is short and the
    full re-examination takes far longer than the code. The examine ⇄ gate loop then runs as before for
    ``later_version``; ``BuildResult.early`` tells the caller whether ``version`` already went live."""
    import shutil

    ctx = {"order_id": order_id, "sim_run_id": sim_run_id, "product_id": product_id, "product_version": version}
    checks_dir = Path(os.environ.get("SIMHOURS_WORKDIR", str(Path.home() / ".vdh" / "work"))) / "examiner" / product_id
    mold_path = repo.workspace / "mold" / "mold.json"
    quick_dir: Path | None = None
    if on_ready is not None and (checks_dir / "checks").is_dir():
        quick_dir = checks_dir.parent / f"{product_id}__prechange"
        shutil.rmtree(quick_dir, ignore_errors=True)
        shutil.copytree(checks_dir, quick_dir, ignore=shutil.ignore_patterns("superseded", ".git"))

    async def examine() -> dict[str, Any]:
        emodel, _ = _route(svc, "examine", "", 1)
        async with svc.stage("examine.change", **ctx, model=emodel) as est:
            out = await svc.examine(
                mold_path=mold_path,
                product_id=product_id,
                out_dir=checks_dir,
                conversation=None,
                tools=None,
                samples=None,
                stage=est,
                change=True,
            )
            est.note(f"{len(out.get('checks') or [])} checks")
            return out

    exam_task = asyncio.create_task(examine())
    feedback: list[str] | None = None
    gate_res: dict[str, Any] | None = None
    sha = None
    early = False
    gate_version = version
    for attempt in range(1, MAX_CHANGE_LOOPS + 1):
        bmodel, bturns = _route(svc, "implement.change", "sonnet", 20)
        async with svc.stage("implement.change", **ctx, model=bmodel, attempt=attempt) as st:
            guarded = impl.snapshot_protected(repo.workspace)
            run = await svc.claude(
                repo.workspace,
                impl.build_prompt(feedback, change=True),
                model=bmodel,
                max_turns=bturns,
                timeout_s=1200,
                purpose=f"change {version} a{attempt}",
            )
            st.add_runs([run])
            _guard_builder(repo.workspace, guarded, st)
            vis = impl.run_visible_tests(repo.workspace)
            sha = await repo.commit(
                f"Change {gate_version} (attempt {attempt}): {vis['summary']}"[:200],
                issue_ref=issue,
                stage_run_id=st.id,
            )
            st.set_commit(sha, issue)
        if attempt == 1 and quick_dir is not None and on_ready is not None:
            try:
                early = await _quick_switch(svc, ctx, repo, mold, quick_dir, version, sha, attempt, on_ready)
            except Exception as e:  # the early switch is an optimisation: the full path still runs
                log.warning("change %s: early switch skipped: %s", version, e)
                early = False
            if early:
                gate_version = later_version or version
                ctx["product_version"] = gate_version
        if not exam_task.done():
            await exam_task
        budget_stop = svc.over_budget(order_id)
        last = attempt == MAX_CHANGE_LOOPS or budget_stop
        async with svc.stage("gate.change", **ctx, model=None, attempt=attempt) as st:
            gate_res = await svc.gate(
                release_dir=repo.workspace,
                checks_dir=checks_dir,
                mold=mold,
                stage=st,
                version=gate_version,
                final=last,
            )
            st.note(_gate_note(gate_res))
            if budget_stop:
                st.note(f"order spend ${svc.spent.get(order_id)} reached the cap ${svc.max_order_usd}: last attempt")
            if not gate_res.get("passed"):
                st.fail(_gate_note(gate_res))
        if last or gate_res.get("clean", gate_res.get("passed")):
            break
        feedback = list(gate_res.get("feedback") or [])
    await repo.push()
    return BuildResult(
        bool(gate_res and gate_res.get("passed")),
        gate_version,
        sha,
        repo.url,
        repo.workspace,
        gate_res,
        early=early,
    )


async def _quick_switch(
    svc: Services,
    ctx: dict[str, Any],
    repo: Repo,
    mold: Mold,
    quick_dir: Path,
    version: str,
    sha: str | None,
    attempt: int,
    on_ready: Callable[[str, str | None, dict[str, Any]], Awaitable[bool]],
) -> bool:
    async with svc.stage("gate.change.quick", **ctx, model=None, attempt=attempt) as st:
        quick = await svc.gate(
            release_dir=repo.workspace,
            checks_dir=quick_dir,
            mold=mold,
            stage=st,
            version=version,
            final=True,
            quick=True,
        )
        st.note("pre-switch gate on the checks written before this change; " + _gate_note(quick))
        if quick.get("unsafe"):
            st.fail(f"money unsafe: {quick['unsafe'][:5]}; not switching early")
            return False
    await repo.push()
    return bool(await on_ready(version, sha, quick))
