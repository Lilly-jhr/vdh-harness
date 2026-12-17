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
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.stages.pipeline import Services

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

    def add_call(self, usage: dict[str, Any], *, provider: str = "dashscope", base_url_kind: str = "openai_compat"
                 ) -> None:
        """A direct (non-agent) model call, e.g. the change classifier."""
        from harness.routing.providers import CallResult

        self.sr.record(CallResult(provider=provider, model=str(usage.get("model") or "?"), base_url_kind=base_url_kind,
                                  started_at=datetime.now(UTC), latency_ms=int(usage.get("latency_ms") or 0),
                                  ok=bool(usage.get("ok")), tokens_in=usage.get("tokens_in"),
                                  tokens_out=usage.get("tokens_out"),
                                  reported_cost_usd=Decimal(str(usage["cost_usd"])) if usage.get("cost_usd") else None,
                                  error=usage.get("error")))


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
        return await asyncio.to_thread(self.repo.commit, message, issue_ref=issue_ref,
                                       harness_run_id=self.harness_run_id, stage_run_id=stage_run_id)

    async def push(self) -> None:
        await asyncio.to_thread(self.repo.push)


def make_services(*, harness_run_id: str, rehearsal: bool, routing: dict[str, dict[str, Any]] | None = None,
                  examine: Any = None, gate: Any = None, ledger: Path | None = None) -> Services:
    from harness.gitops.products import ensure_product_repo
    from harness.ledger.stages import stage_run
    from harness.routing.adapters.claude_code import run_claude

    repos: dict[str, RepoAdapter] = {}

    async def claude(ws: Path, prompt: str, *, model: str, max_turns: int, timeout_s: float, purpose: str) -> dict:
        sr = current_stage.get()
        return await run_claude(ws, prompt, model=model, max_turns=max_turns, timeout_s=timeout_s, purpose=purpose,
                                stage_ctx=sr.sr if sr else None)

    async def repo_for(pid: str) -> RepoAdapter:
        if pid not in repos:
            r = await asyncio.to_thread(ensure_product_repo, pid, rehearsal,
                                        description=f"Product {pid}, built by the VDH harness")
            repos[pid] = RepoAdapter(r, harness_run_id)
        return repos[pid]

    @contextlib.asynccontextmanager
    async def stage(name: str, *, order_id: str, sim_run_id: str, product_id: str, product_version: str,
                    model: str | None, attempt: int = 1):
        route = (routing or {}).get(name) or {}
        async with stage_run(name, harness_run_id=harness_run_id, order_id=order_id, sim_run_id=sim_run_id,
                             order_kind="change" if ".change" in name or name.startswith("change") else "new_product",
                             product_id=product_id, product_version=product_version, attempt=attempt,
                             routing_version=1, harness=route.get("harness") or ("claude_code" if model else "none"),
                             provider=route.get("provider") or ("claude_code_cli" if model else None), model=model,
                             ledger=ledger) as sr:
            ad = StageAdapter(sr)
            token = current_stage.set(ad)
            try:
                yield ad
            finally:
                current_stage.reset(token)

    async def no_examiner(**_: Any) -> dict[str, Any]:
        raise RuntimeError("examiner not wired")

    async def no_gate(**_: Any) -> dict[str, Any]:
        raise RuntimeError("gate not wired")

    return Services(claude=claude, repo_for=repo_for, stage=stage, examine=examine or no_examiner,
                    gate=gate or no_gate, routing=routing or {}, harness_run_id=harness_run_id)


def default_routing() -> dict[str, dict[str, Any]]:
    """Local profile (config/routing.yaml) as the pipeline needs it: stage → model, turns."""
    from harness.routing.config import load_routing  # type: ignore[attr-defined]

    try:
        cfg = load_routing()
        prof = cfg.profiles[os.environ.get("VDH_PROFILE", "local")]
        return {k: {"model": v.model, "max_turns": (v.extra or {}).get("max_turns"), "harness": v.harness,
                    "provider": v.provider} for k, v in prof.items()}
    except Exception:
        return {"mold": {"model": "opus", "max_turns": 60}, "implement": {"model": "sonnet", "max_turns": 40},
                "implement.change": {"model": "sonnet", "max_turns": 20}}
