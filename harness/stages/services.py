"""Wire the pipeline's injected services to the real harness pieces.

* ``claude``  → harness.routing.adapters.claude_code.run_claude (jailed Claude Code; the model call row is
  written to the current stage run automatically)
* ``repo_for`` → harness.gitops.products.ensure_product_repo (GitHub App, or a local bare remote)
* ``stage``   → harness.ledger.stages.stage_run (one hash-chained stage_runs row per stage run)
* ``examine`` / ``gate`` → harness.examiner (hidden checks, kept outside every product workspace)
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.stages.pipeline import Services

log = logging.getLogger("vdh.stages")

current_stage: contextvars.ContextVar[Any] = contextvars.ContextVar("vdh_stage", default=None)


class StageAdapter:
    """The small surface the pipeline uses on a ledger stage run."""

    def __init__(self, sr: Any):
        self.sr = sr

    @property
    def id(self) -> str:
        return self.sr.stage_run_id

    def note(self, text: str) -> None:
        self.sr.note = (f"{self.sr.note}; {text}" if self.sr.note else text)[:2000]

    def fail(self, text: str) -> None:
        self.sr.outcome = "fail"
        self.note(text)

    def set_commit(self, sha: str | None, issue: str | None) -> None:
        if sha:
            self.sr.commit_sha = sha
        if issue:
            self.sr.issue_ref = issue

    def add_runs(self, runs: list[dict[str, Any]]) -> None:
        for r in runs:  # run_claude already recorded its call on this stage; keep the transcript pointer
            if r.get("transcript_path"):
                self.sr.artifacts.append(str(r["transcript_path"]))

    def add_call(
        self, usage: dict[str, Any], *, provider: str = "dashscope", base_url_kind: str = "openai_compat"
    ) -> None:
        """A direct (non-agent) model call, e.g. the change classifier."""
        from harness.routing.providers import CallResult

        self.sr.record(
            CallResult(
                provider=provider,
                model=str(usage.get("model") or "?"),
                base_url_kind=base_url_kind,
                started_at=datetime.now(UTC),
                latency_ms=int(usage.get("latency_ms") or 0),
                ok=bool(usage.get("ok")),
                tokens_in=usage.get("tokens_in"),
                tokens_out=usage.get("tokens_out"),
                reported_cost_usd=Decimal(str(usage["cost_usd"])) if usage.get("cost_usd") else None,
                error=usage.get("error"),
            )
        )


class RepoAdapter:
    def __init__(self, repo: Any, harness_run_id: str):
        self.repo, self.harness_run_id = repo, harness_run_id

    @property
    def url(self) -> str | None:
        u = getattr(self.repo, "url", None)
        return u if isinstance(u, str) and u.startswith("https://") else None

    @property
    def workspace(self) -> Path:
        return self.repo.ws

    async def issue(self, title: str, body: str, labels: list[str] | None = None) -> str:
        return (await asyncio.to_thread(self.repo.open_issue, title, body, labels)).ref

    async def commit(self, message: str, *, issue_ref: str, stage_run_id: str) -> str | None:
        return await asyncio.to_thread(
            self.repo.commit,
            message,
            issue_ref=issue_ref,
            harness_run_id=self.harness_run_id,
            stage_run_id=stage_run_id,
        )

    async def push(self) -> None:
        await asyncio.to_thread(self.repo.push)


def ledger_stage(name: str) -> str:
    """The ledger's stage for a routing step name: "implement.change" -> "implement", "change.fast" -> "change"."""
    return name.split(".", 1)[0]


def make_services(
    *,
    harness_run_id: str,
    rehearsal: bool,
    routing: dict[str, dict[str, Any]] | None = None,
    examine: Any = None,
    gate: Any = None,
    ledger: Path | None = None,
) -> Services:
    from harness.gitops.products import ensure_product_repo
    from harness.ledger.stages import stage_run
    from harness.routing.adapters.claude_code import run_claude

    repos: dict[str, RepoAdapter] = {}

    async def claude(ws: Path, prompt: str, *, model: str, max_turns: int, timeout_s: float, purpose: str) -> dict:
        sr = current_stage.get()
        return await run_claude(
            ws,
            prompt,
            model=model,
            max_turns=max_turns,
            timeout_s=timeout_s,
            purpose=purpose,
            stage_ctx=sr.sr if sr else None,
        )

    async def repo_for(pid: str) -> RepoAdapter:
        if pid not in repos:
            r = await asyncio.to_thread(
                ensure_product_repo, pid, rehearsal, description=f"Product {pid}, built by the VDH harness"
            )
            repos[pid] = RepoAdapter(r, harness_run_id)
        return repos[pid]

    @contextlib.asynccontextmanager
    async def stage(
        name: str,
        *,
        order_id: str,
        sim_run_id: str,
        product_id: str,
        product_version: str,
        model: str | None,
        attempt: int = 1,
    ):
        route = (routing or {}).get(name) or {}
        # Routing keys can be sub-steps ("implement.change", "change.classify"); the ledger records the base
        # stage ("implement", "change") and order_kind says it served a change order.
        async with stage_run(
            ledger_stage(name),
            harness_run_id=harness_run_id,
            order_id=order_id,
            sim_run_id=sim_run_id,
            order_kind="change" if ".change" in name or name.startswith("change") else "new_product",
            product_id=product_id,
            product_version=product_version,
            attempt=attempt,
            routing_version=1,
            harness=route.get("harness") or ("claude_code" if model else "none"),
            provider=route.get("provider") or ("claude_code_cli" if model else None),
            model=model,
            ledger=ledger,
        ) as sr:
            ad = StageAdapter(sr)
            if "." in name:
                ad.note(f"step {name}")
            token = current_stage.set(ad)
            try:
                yield ad
            finally:
                current_stage.reset(token)
                try:  # bookkeeping for the spend cap must never fail a stage
                    svc.spent[order_id] = svc.spent.get(order_id, Decimal(0)) + (sr.cost_so_far or Decimal(0))
                except Exception:
                    log.exception("spend bookkeeping failed for %s", order_id)

    async def no_examiner(**_: Any) -> dict[str, Any]:
        raise RuntimeError("examiner not wired")

    async def no_gate(**_: Any) -> dict[str, Any]:
        raise RuntimeError("gate not wired")

    cap = os.environ.get("VDH_MAX_ORDER_USD", "30")
    svc = Services(
        claude=claude,
        repo_for=repo_for,
        stage=stage,
        examine=examine or no_examiner,
        gate=gate or no_gate,
        routing=routing or {},
        harness_run_id=harness_run_id,
        max_order_usd=None if cap in ("", "0", "none") else Decimal(cap),
    )
    return svc


EXAMINER_MODEL = "qwen3.6-plus"  # the examiner the rehearsals ran with; VDH_EXAMINE_MODEL overrides


def examiner_model() -> Any:
    """The examiner's model: a full VDH_EXAMINE_* set in the environment, else DashScope from the
    harness settings (.env is read by Settings, not exported to the environment) with VDH_EXAMINE_MODEL
    or qwen3.6-plus. Never the app reader's cheap DASHSCOPE_MODEL."""
    from harness.config import Settings
    from harness.examiner import examiner as ex

    e = os.environ
    if e.get("VDH_EXAMINE_BASE_URL") and e.get("VDH_EXAMINE_API_KEY") and e.get("VDH_EXAMINE_MODEL"):
        return ex.OpenAICompatModel(e["VDH_EXAMINE_BASE_URL"], e["VDH_EXAMINE_API_KEY"], e["VDH_EXAMINE_MODEL"])
    s = Settings()
    if s.dashscope_base_url and s.dashscope_api_key:
        return ex.OpenAICompatModel(
            s.dashscope_base_url,
            s.dashscope_api_key.get_secret_value(),
            e.get("VDH_EXAMINE_MODEL") or EXAMINER_MODEL,
        )
    return ex.OpenAICompatModel.from_env()  # FREE_TIER_* or a clear "no examiner model configured"


def _load_mold(mold_or_path: Any) -> Any:
    from harness.mold.models import Mold

    if isinstance(mold_or_path, Mold):
        return mold_or_path
    return Mold.model_validate_json(Path(mold_or_path).read_text(encoding="utf-8"))


def _publish(product_id: str, paths: list[Path], base: Path, stage: Any) -> str | None:
    """Push checks to the checks repo as the examiner App. Evidence, not a release blocker: a failure is
    noted on the stage and the build goes on."""
    if os.environ.get("VDH_PUBLISH_CHECKS", "1") != "1" or not paths:
        return None
    try:
        from harness.gitops.checks_repo import publish_checks

        res = publish_checks(
            product_id, paths, base=base, subdir="checks", message=f"examiner: {len(paths)} checks for {product_id}"
        )
        return res.commit_sha
    except Exception as e:
        if stage is not None:
            stage.note(f"checks not published: {type(e).__name__}: {str(e)[:200]}")
        return None


def _conversation_text(conv: Any) -> str:
    if not conv:
        return ""
    if isinstance(conv, Path):
        return conv.read_text(encoding="utf-8", errors="replace") if conv.is_file() else ""
    if isinstance(conv, str):
        return conv
    return "\n".join(str(t) for t in conv)


def _retire_old_checks(out_dir: Path, new: list[Any], changed_rules: list[str] | None, stage: Any) -> None:
    """Move checks that the new set replaces to ``superseded/<stamp>/`` (outside ``checks/``, so the gate
    no longer loads them): all of them for a new build; for a change, those covering a changed rule and
    the derived cross-cutting ones (they are derived again)."""
    import json
    import shutil

    cdir = out_dir / "checks"
    if not cdir.is_dir():
        return
    dest = out_dir / "superseded" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    new_ids = {c.check_id for c in new}
    moved = 0
    for f in sorted(cdir.glob("*.json")):
        if changed_rules is not None:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                d = {}
            cid, covers = str(d.get("check_id") or f.stem), set(d.get("covers") or [])
            if not (cid in new_ids or cid.startswith("X-") or covers & set(changed_rules)):
                continue
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), dest / f.name)
        moved += 1
    if moved and stage is not None:
        stage.note(f"{moved} earlier checks moved to {dest.name}")


def make_examiner(*, model: Any = None, max_calls: int | None = 16):
    """examine(mold_path, product_id, out_dir, conversation, tools, samples, stage, change=False) -> {"checks"}.

    A non-Claude model writes black-box checks per rule from the mold alone (never the code); cross-cutting
    checks (duplicates, outages, injection, concurrency) are derived in code. Checks live in
    ``out_dir`` = ``$SIMHOURS_WORKDIR/examiner/<product>``, outside every product workspace."""
    from harness.examiner import examiner as ex
    from harness.examiner.world_double import catalogue_from

    async def examine(
        *,
        mold_path: Path,
        product_id: str,
        out_dir: Path,
        conversation: Any = None,
        tools: Any = None,
        samples: Any = None,
        stage: Any = None,
        change: bool = False,
    ) -> dict[str, Any]:
        mold = _load_mold(mold_path)
        catalogue = catalogue_from(mold)
        m = model or examiner_model()
        conv = _conversation_text(conversation)
        only = None
        if change:  # re-examine only the rules of the newest rule set; earlier checks stay
            only = sorted({r.id for r in mold.rule_sets[-1].rules if r.status == "active"}) or None
        rep = await asyncio.to_thread(
            ex.examine,
            mold,
            catalogue,
            m,
            conversations=conv[:60000],
            rules_per_call=2,
            max_calls=max_calls,
            only_rules=only,
        )
        for call in rep.calls:
            if stage is not None:
                stage.add_call({**call, "ok": True})
        base = list(rep.checks)
        _retire_old_checks(Path(out_dir), base, only if change else None, stage)
        if change:  # keep the checks of rules this change did not touch
            from harness.examiner.runner import load_checks

            have = {c.check_id for c in base}
            base += [c for c in load_checks(Path(out_dir) / "checks") if c.check_id not in have]
        schemas = {d.kind: d.payload_schema for d in mold.deliveries if d.payload_schema}
        checks = base + ex.cross_cutting_checks(base, catalogue, payload_schemas=schemas)
        paths = await asyncio.to_thread(
            ex.save_checks,
            product_id,
            checks,
            workdir=Path(out_dir).parent.parent,
            tools=catalogue,
            rules=ex.rules_from_mold(mold),
        )
        commit = await asyncio.to_thread(_publish, product_id, paths, Path(out_dir), stage)
        if stage is not None and rep.errors:
            stage.note("examiner: " + "; ".join(rep.errors)[:600])
        return {
            "checks": [c.check_id for c in checks],
            "errors": rep.errors,
            "checks_commit": commit,
            "model": getattr(m, "name", None),
        }

    return examine


def make_gate(*, model: Any = None):
    """gate(release_dir, checks_dir, mold, stage, version, attempt, final) -> pipeline gate dict."""
    from harness.examiner import examiner as ex
    from harness.examiner.gate import GateConfig, run_gate
    from harness.examiner.runner import load_checks
    from harness.examiner.world_double import catalogue_from

    async def gate(
        *,
        release_dir: Path,
        checks_dir: Path,
        mold: Any,
        stage: Any = None,
        version: str = "candidate",
        final: bool = False,
        quick: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        """``quick``: the pre-switch gate of a change (hidden checks only: no mutation run, no disputes)."""
        mold = _load_mold(mold)
        checks = load_checks(Path(checks_dir) / "checks")
        if not checks:
            return {
                "passed": False,
                "feedback": ["no hidden checks were written"],
                "passed_checks": 0,
                "total_checks": 0,
                "mutation_score": None,
            }
        try:
            m = None if quick else (model or examiner_model())
        except RuntimeError:
            m = None
        cfg = GateConfig(
            release_dir=Path(release_dir),
            checks=checks,
            catalogue=catalogue_from(mold),
            rules=ex.rules_from_mold(mold),
            product_id=mold.product.product_id,
            version=version,
            mold_version=mold.product.version,
            checks_dir=Path(checks_dir),
            workdir=Path(checks_dir).parent.parent,
            stage_run_id=getattr(stage, "id", None),
            min_mutation_score=float(os.environ.get("VDH_MIN_MUTATION", "0.80")),
            mutation_time_s=float(os.environ.get("VDH_MUTATION_TIME_S", "300")),
            final_attempt=final or quick,
            examiner_model=m,
            **({"max_mutants": 0} if quick else {}),
        )
        out = await run_gate(cfg)
        rec = out.record
        passed_checks = sum(1 for r in rec.results if r.passed_all)
        money = [r for r in rec.results if r.money]
        if stage is not None:
            stage.sr.artifacts.append(str(out.record_path))
            for reason in rec.reasons[:6]:
                stage.note(reason[:300])
        by_id = {c.check_id: c for c in checks}
        ok_ids = {r.check_id for r in rec.results if r.passed_all}
        # money freezes only on evidence the app can pay twice or lose work: a failing exactly-once /
        # outage check derived from a base check the app passes
        unsafe = [
            r.check_id
            for r in rec.results
            if not r.passed_all
            and r.check_id in by_id
            and by_id[r.check_id].origin == "template"
            and by_id[r.check_id].derived_from in ok_ids
        ]
        return {
            "passed": rec.verdict in ("release", "release_degraded"),
            "clean": rec.verdict == "release",
            "verdict": rec.verdict,
            "unsafe": unsafe,
            "feedback": list(rec.feedback_to_builder),
            "passed_checks": passed_checks,
            "total_checks": len(rec.results),
            "mutation_score": float(rec.mutation_score) if rec.mutation_score is not None else None,
            "money_passed": all(r.passed_all for r in money) if money else None,
            "uncovered_rules": list(rec.uncovered_rules),
            "record_path": str(out.record_path),
        }

    return gate


def default_routing() -> dict[str, dict[str, Any]]:
    """Local profile (config/routing.yaml) as the pipeline needs it: stage → model, turns."""
    from harness.routing.config import load_routing  # type: ignore[attr-defined]

    try:
        cfg = load_routing()
        prof = cfg.profiles[os.environ.get("VDH_PROFILE", "local")]
        return {
            k: {
                "model": v.model,
                "max_turns": (v.extra or {}).get("max_turns"),
                "harness": v.harness,
                "provider": v.provider,
            }
            for k, v in prof.items()
        }
    except Exception:
        return {
            "mold": {"model": "opus", "max_turns": 60},
            "implement": {"model": "sonnet", "max_turns": 40},
            "implement.change": {"model": "sonnet", "max_turns": 20},
        }
