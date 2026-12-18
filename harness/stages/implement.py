"""Stages ``scaffold`` and ``implement`` (and ``implement.change``).

scaffold: lay out the product workspace (a git work tree of the product repo):
```
app/main.py, app/kernel/**      kernel, copied from templates/kernel_app (hash-locked: kernel.lock)
app/domain/params.json          generated from the mold (harness.mold.params)
app/domain/handlers.py          stub; the builder replaces it
KERNEL.md                       the kernel contract the builder codes against
mold/mold.json, mold/MOLD.md    the mold; mold/tools.json + mold/samples/*.json from the world
tests/                          the builder's own tests (NOT the hidden checks)
```
implement: the builder (routing stage ``implement``; Claude Code locally) writes ``app/domain/`` and its
tests until its own tests pass. Gate feedback comes back as rule ids + one-line hints only.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from harness.mold.models import Mold
from harness.mold.params import write_params
from harness.stages.mold_stage import render_mold_md

REPO_ROOT = Path(__file__).resolve().parents[2]
KERNEL_TEMPLATE = REPO_ROOT / "templates" / "kernel_app"
KERNEL_FILES = ("app/__init__.py", "app/main.py", "app/kernel", "KERNEL.md")

STUB = '''"""Domain code for this product: written by the builder from mold/ (see KERNEL.md)."""

from app.kernel.contract import Delivery, Outcome


def entity_of(d: Delivery) -> str | None:
    return None


async def decide(d: Delivery, ctx) -> Outcome:
    return Outcome("rejected", f"not implemented yet: {d.kind}")
'''

BUILD_PROMPT = """You are the builder of a software factory. Build this product's domain code.

Read, in this order: KERNEL.md (the fixed kernel contract you code against), mold/MOLD.md and
mold/mold.json (the client's rules, each with its source, params, boundaries, examples and defaults),
mold/tools.json (exact tool names, argument names and schemas) and mold/samples/ (real responses from
the client's services: use them to see field names, money units and nesting).

Then write `app/domain/handlers.py` (and any helper modules under `app/domain/`) implementing EVERY
active rule in the mold, every delivery kind the mold lists, the approvals, escalation and reply
style, following KERNEL.md exactly. Read all numbers from params via ctx.rule_set(); never hard-code
them. Write tests under `tests/` (pytest) that cover every rule, both sides of every boundary, the
precedence between rules, missing identification, customer text that tries to give instructions,
an outage (retryable WorldError) and a repeated approval. Run `python -m pytest -q tests` and fix
until all pass. Do not edit app/kernel/, app/main.py, KERNEL.md, mold/ or app/domain/params.json.
Finish with a short summary of what you implemented and any rule you could not implement."""

CHANGE_PROMPT = """You are the builder of a software factory. The client sent a change order; the mold
has a new rule set (see the changelog at the end of mold/MOLD.md and the newest entry in
mold/mold.json `rule_sets`, which is effective from its `effective_from`). params.json already holds
the new rule set's numbers. Update `app/domain/` so decisions follow the NEW rules for deliveries whose
anchor date falls on or after `effective_from` and the OLD rules before it (use ctx.rule_set(anchor)),
add tests for both sides of the change, run `python -m pytest -q tests` until green. Do not edit
app/kernel/, app/main.py, KERNEL.md, mold/ or params.json. Finish with a short summary."""


def tree_hash(root: Path, rels: tuple[str, ...] = KERNEL_FILES) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in rels:
        p = root / rel
        files = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p] if p.is_file() else []
        for f in files:
            if "__pycache__" in f.parts:
                continue
            out[str(f.relative_to(root))] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def scaffold(
    ws: Path,
    mold: Mold,
    *,
    tools: list[dict] | None,
    samples: list[dict] | None,
    timezone: str | None = None,
    keep_domain: bool = False,
) -> dict[str, Any]:
    """Write the kernel, mold files and params into ``ws`` (an existing or new git work tree)."""
    ws.mkdir(parents=True, exist_ok=True)
    for rel in KERNEL_FILES:
        src, dst = KERNEL_TEMPLATE / rel, ws / rel
        if dst.exists():
            shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
        dst.parent.mkdir(parents=True, exist_ok=True)
        (
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
            if src.is_dir()
            else shutil.copy2(src, dst)
        )
    dom = ws / "app" / "domain"
    dom.mkdir(parents=True, exist_ok=True)
    (dom / "__init__.py").touch()
    if not keep_domain or not (dom / "handlers.py").exists():
        (dom / "handlers.py").write_text(STUB, encoding="utf-8")
    params = write_params(mold, dom / "params.json", timezone=timezone)
    md = ws / "mold"
    (md / "samples").mkdir(parents=True, exist_ok=True)
    (md / "mold.json").write_text(
        mold.model_dump_json(indent=1, by_alias=True, exclude_none=True) + "\n", encoding="utf-8"
    )
    (md / "MOLD.md").write_text(render_mold_md(mold) + _changelog_md(mold), encoding="utf-8")
    (md / "tools.json").write_text(json.dumps(tools or [], indent=1) + "\n", encoding="utf-8")
    for i, s in enumerate(samples or []):
        tool = str(s.get("tool") or "sample").replace("/", "_")
        (md / "samples" / f"{i:02d}-{tool}.json").write_text(
            json.dumps(s, indent=1, default=str) + "\n", encoding="utf-8"
        )
    (ws / "tests").mkdir(exist_ok=True)
    (ws / "tests" / "__init__.py").touch()
    gi = ws / ".gitignore"
    if not gi.exists():
        gi.write_text("__pycache__/\n*.pyc\n.pytest_cache/\nstate.db*\nlogs/\n", encoding="utf-8")
    lock = tree_hash(ws)
    (ws / "kernel.lock").write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return params


def _changelog_md(mold: Mold) -> str:
    if not mold.changelog:
        return ""
    lines = ["## Changelog", ""]
    for c in mold.changelog:
        eff = c.effective_from.isoformat() if c.effective_from else "now"
        lines.append(f"- {c.version} ({c.order_id}, effective {eff}): {c.summary}")
        for rc in c.rules_changed:
            lines.append(f"  - {rc.id}: {rc.before!r} → {rc.after!r}")
    return "\n".join(lines) + "\n"


PROTECTED = ("app/domain/params.json", "mold")  # written by the harness from the mold; the builder reads them


def snapshot_protected(ws: Path) -> dict[str, bytes]:
    """The harness-written files the builder must not change (amounts, limits, fees, the mold itself)."""
    return {rel: data for rel, data in _protected_files(ws).items()}


def restore_protected(ws: Path, snap: dict[str, bytes]) -> list[str]:
    """Put the protected files back exactly as the harness wrote them; returns what the builder changed."""
    have = _protected_files(ws)
    changed = sorted({k for k in snap if have.get(k) != snap[k]} | {k for k in have if k not in snap})
    for rel in changed:
        p = ws / rel
        if rel in snap:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(snap[rel])
        else:
            p.unlink(missing_ok=True)
    return changed


def _protected_files(ws: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for rel in PROTECTED:
        p = ws / rel
        files = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p] if p.is_file() else []
        for f in files:
            if "__pycache__" not in f.parts:
                out[str(f.relative_to(ws))] = f.read_bytes()
    return out


def kernel_intact(ws: Path) -> list[str]:
    """Files under the kernel that differ from kernel.lock (the builder must not edit them)."""
    lock_p = ws / "kernel.lock"
    if not lock_p.is_file():
        return ["kernel.lock missing"]
    want = json.loads(lock_p.read_text(encoding="utf-8"))
    have = tree_hash(ws)
    return sorted({k for k in want if have.get(k) != want[k]} | {k for k in have if k not in want})


def run_visible_tests(ws: Path, timeout_s: float = 300) -> dict[str, Any]:
    """The builder's own tests, run by the harness (not inside the builder's session)."""
    try:
        p = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider", "tests"],
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ws), "HOME": str(ws)},
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "summary": "visible tests timed out"}
    tail = (p.stdout or p.stderr).strip().splitlines()[-1:] or [""]
    return {"ok": p.returncode == 0, "summary": tail[0][:300], "returncode": p.returncode}


def build_prompt(feedback: list[str] | None = None, *, change: bool = False) -> str:
    base = CHANGE_PROMPT if change else BUILD_PROMPT
    if not feedback:
        return base
    return (
        base + "\n\nThe release gate's hidden checks failed on the lines below. They were written by a "
        "separate examiner model from the same mold, and that model makes mistakes (it forgets fees, expects "
        "the wrong answer status, or forbids harmless calls). For each line: re-read the rule in the mold. "
        "If the mold supports the examiner, fix the domain code and add a test for that scenario. If the mold "
        "contradicts the examiner, keep the code and write one line in NOTES.md saying why (rule id + "
        "quote). Never change behaviour the mold decides just to satisfy a check. Then rerun your tests.\n"
        + "\n".join(f"- {f}" for f in feedback)
    )
