"""AST mutation testing of a product release against its hidden checks (PLAN.md D6).

Targets: ``app/domain/**/*.py`` when the release has a domain package; otherwise (older single-package
apps) every ``app/*.py`` except the plumbing files (kernel, main, state, world adapter, __init__).

Operators (deterministic, our own ``ast`` transformer):

* ``ROR``   ``<``↔``<=``, ``>``↔``>=``, ``==``↔``!=``, ``in``↔``not in``
* ``CRP``   integer constant ±1
* ``AOR``   ``+``↔``-`` (numeric contexts only)
* ``LOGIC`` ``and``↔``or``
* ``RET``   a returned string literal → another returned string literal from the same module
* ``GUARD`` the body of a guard ``if`` (one that returns/raises/continues) replaced by ``pass``

Plus *planted* (semantic) mutants given as text patches. Each mutant is a copy of the release with one
file rewritten; the hidden checks run once each (k=1, fail fast). Killed = any check fails (a mutant that
cannot start is killed by every check).
"""

from __future__ import annotations

import ast
import asyncio
import difflib
import random
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from harness.examiner.models import Check, MutantRecord
from harness.examiner.runner import RunConfig, passed, run_checks
from harness.examiner.world_double import DoubleServer

PLUMBING = {"kernel", "main", "state", "world_adapter", "__init__", "__main__"}
NOISY_CALLS = {"trace", "debug", "info", "warning", "error", "exception", "critical", "log"}
SLOW_CLASSES = {"outage_deferred"}  # excluded from mutant runs (minutes per survivor); still gated

ROR = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}


def target_files(release_dir: Path) -> list[Path]:
    rel = Path(release_dir)
    domain = rel / "app" / "domain"
    if domain.is_dir():
        return sorted(p for p in domain.rglob("*.py") if "__pycache__" not in p.parts and p.stem != "__init__")
    app = rel / "app"
    if not app.is_dir():
        return []
    return sorted(
        p
        for p in app.rglob("*.py")
        if "__pycache__" not in p.parts
        and p.stem not in PLUMBING
        and not any(part in PLUMBING for part in p.relative_to(app).parts[:-1])
    )


@dataclass
class Candidate:
    operator: str
    file: Path
    line: int
    ordinal: int  # n-th node of this operator in traversal order
    detail: str


@dataclass
class Plant:
    """A planted (semantic) mutant: replace ``old`` by ``new`` once in ``file`` (relative to the release)."""

    name: str
    file: str
    old: str
    new: str
    rule_tags: list[str] = field(default_factory=list)
    equivalent_if_survives: str | None = None  # triage note: why surviving is expected (a redundant guard)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    out = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            out[c] = p
    return out


def _skip(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Inside logging/tracing calls, f-strings, docstrings or annotations: mutating there is noise."""
    n = node
    while n in parents:
        p = parents[n]
        if isinstance(p, ast.JoinedStr):
            return True
        if isinstance(p, ast.Call):
            f = p.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if name in NOISY_CALLS:
                return True
        if isinstance(p, ast.arg | ast.AnnAssign) and n is getattr(p, "annotation", None):
            return True
        n = p
    return False


def _is_str(n: ast.AST) -> bool:
    return isinstance(n, ast.JoinedStr) or (isinstance(n, ast.Constant) and isinstance(n.value, str))


def _is_guard(node: ast.If) -> bool:
    return bool(node.body) and not node.orelse and isinstance(node.body[-1], ast.Return | ast.Raise | ast.Continue)


def _returned_strings(tree: ast.AST) -> list[str]:
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
            out.append(n.value.value)
    return sorted(set(out))


def candidates(path: Path) -> list[Candidate]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parents = _parents(tree)
    rets = _returned_strings(tree)
    out: list[Candidate] = []
    counters: dict[str, int] = {}

    def add(op: str, node: ast.AST, detail: str) -> None:
        counters[op] = counters.get(op, 0) + 1
        out.append(Candidate(op, path, getattr(node, "lineno", 0), counters[op] - 1, detail))

    for node in _walk_ordered(tree):
        if _skip(node, parents):
            continue
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in ROR:
            add("ROR", node, f"{type(node.ops[0]).__name__}->{ROR[type(node.ops[0])].__name__}")
        elif isinstance(node, ast.Constant) and type(node.value) is int:
            add("CRP+", node, f"{node.value}->{node.value + 1}")
            add("CRP-", node, f"{node.value}->{node.value - 1}")
        elif (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Add | ast.Sub)
            and not (_is_str(node.left) or _is_str(node.right))
        ):
            add("AOR", node, "+->-" if isinstance(node.op, ast.Add) else "-->+")
        elif isinstance(node, ast.BoolOp):
            add("LOGIC", node, "and->or" if isinstance(node.op, ast.And) else "or->and")
        elif (
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and len(rets) > 1
        ):
            add("RET", node, f"{node.value.value!r}->other")
        elif isinstance(node, ast.If) and _is_guard(node):
            add("GUARD", node, "guard body -> pass")
    return out


def _walk_ordered(tree: ast.AST):
    """Deterministic pre-order traversal (ast.walk is BFS, also deterministic, but pre-order reads better)."""
    yield tree
    for child in ast.iter_child_nodes(tree):
        yield from _walk_ordered(child)


class _Apply(ast.NodeTransformer):
    def __init__(self, cand: Candidate, rets: list[str]):
        self.c, self.rets = cand, rets
        self.seen = -1
        self.done = False
        self.parents: dict[ast.AST, ast.AST] = {}

    def run(self, tree: ast.AST) -> ast.AST:
        self.parents = _parents(tree)
        # mutate the n-th eligible node of this operator in the same order ``candidates`` used
        for node in _walk_ordered(tree):
            if self.done:
                break
            if _skip(node, self.parents):
                continue
            self._maybe(node)
        return tree

    def _hit(self) -> bool:
        self.seen += 1
        return self.seen == self.c.ordinal

    def _maybe(self, node: ast.AST) -> None:
        op = self.c.operator
        if op == "ROR" and isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in ROR:
            if self._hit():
                node.ops = [ROR[type(node.ops[0])]()]
                self.done = True
        elif op in ("CRP+", "CRP-") and isinstance(node, ast.Constant) and type(node.value) is int:
            if self._hit():
                node.value = node.value + (1 if op == "CRP+" else -1)
                self.done = True
        elif (
            op == "AOR"
            and isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Add | ast.Sub)
            and not (_is_str(node.left) or _is_str(node.right))
        ):
            if self._hit():
                node.op = ast.Sub() if isinstance(node.op, ast.Add) else ast.Add()
                self.done = True
        elif op == "LOGIC" and isinstance(node, ast.BoolOp):
            if self._hit():
                node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
                self.done = True
        elif (
            op == "RET"
            and isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and len(self.rets) > 1
        ):
            if self._hit():
                cur = node.value.value
                others = [r for r in self.rets if r != cur]
                node.value = ast.Constant(others[0])
                self.done = True
        elif op == "GUARD" and isinstance(node, ast.If) and _is_guard(node) and self._hit():
            node.body = [ast.Pass()]
            self.done = True


def mutate_source(cand: Candidate) -> tuple[str, str]:
    """(original unparsed, mutated unparsed) source of the candidate's file."""
    src = cand.file.read_text(encoding="utf-8")
    original = ast.unparse(ast.parse(src))
    tree = ast.parse(src)
    ap = _Apply(cand, _returned_strings(tree))
    tree = ap.run(tree)
    if not ap.done:
        raise ValueError(f"candidate not found: {cand}")
    return original, ast.unparse(ast.fix_missing_locations(tree))


def _diff(a: str, b: str, name: str) -> str:
    lines = list(difflib.unified_diff(a.splitlines(), b.splitlines(), name, name, n=0, lineterm=""))
    return "\n".join(lines[:12])


def select(cands: list[Candidate], max_mutants: int, seed: int = 7) -> list[Candidate]:
    """Stratified, deterministic sample: round-robin over operators, shuffled within each."""
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not crypto
    by_op: dict[str, list[Candidate]] = {}
    for c in cands:
        by_op.setdefault(c.operator.rstrip("+-"), []).append(c)
    for v in by_op.values():
        rng.shuffle(v)
    out: list[Candidate] = []
    ops = sorted(by_op)
    while len(out) < max_mutants and any(by_op.values()):
        for op in ops:
            if by_op[op] and len(out) < max_mutants:
                out.append(by_op[op].pop())
    return out


@dataclass
class _Job:
    mid: str
    kind: str
    operator: str
    file: str
    line: int | None
    tags: list[str]
    apply: Callable[[Path], None]
    diff: str
    equivalent: str | None = None


@dataclass
class MutationReport:
    mutants: list[MutantRecord]
    candidates_total: int
    skipped_for_time: int
    duration_s: float

    @property
    def killed(self) -> int:
        return sum(1 for m in self.mutants if m.status in ("killed", "timeout_killed"))

    @property
    def survived(self) -> int:
        return sum(1 for m in self.mutants if m.status == "survived")

    def score(self, kind: str = "syntactic") -> float | None:
        ms = [m for m in self.mutants if m.kind == kind and m.status in ("killed", "timeout_killed", "survived")]
        if not ms:
            return None
        return sum(1 for m in ms if m.status != "survived") / len(ms)


def _copy_release(release_dir: Path, scratch: Path | None) -> Path:
    d = Path(tempfile.mkdtemp(prefix="vdh-mutant-", dir=scratch))
    shutil.copytree(release_dir, d / "rel", ignore=shutil.ignore_patterns("__pycache__", "*.db", ".git", "logs"))
    return d / "rel"


async def run_mutation(
    release_dir: Path,
    checks: list[Check],
    cfg: RunConfig,
    *,
    max_mutants: int = 40,
    time_budget_s: float = 900.0,
    seed: int = 7,
    plants: list[Plant] | None = None,
    on_mutant: Callable[[MutantRecord], None] | None = None,
) -> MutationReport:
    t0 = time.monotonic()
    release_dir = Path(release_dir).resolve()
    usable = [c for c in checks if c.cls not in SLOW_CLASSES]
    files = target_files(release_dir)
    cands = [c for f in files for c in candidates(f)]
    chosen = select(cands, max_mutants, seed)
    records: list[MutantRecord] = []
    skipped = 0
    server = await DoubleServer().start()
    try:
        jobs: list[_Job] = []
        for i, p in enumerate(plants or []):

            def apply_plant(rel: Path, p: Plant = p) -> None:
                f = rel / p.file
                src = f.read_text(encoding="utf-8")
                if p.old not in src:
                    raise ValueError(f"plant {p.name}: pattern not found in {p.file}")
                f.write_text(src.replace(p.old, p.new, 1), encoding="utf-8")

            jobs.append(
                _Job(
                    f"M-plant-{i:02d}-{p.name}",
                    "semantic",
                    f"PLANT {p.name}",
                    p.file,
                    None,
                    p.rule_tags,
                    apply_plant,
                    f"- {p.old}\n+ {p.new}",
                    p.equivalent_if_survives,
                )
            )
        for i, c in enumerate(chosen):
            original, mutated = mutate_source(c)
            relname = str(c.file.relative_to(release_dir))

            def apply_ast(rel: Path, relname: str = relname, mutated: str = mutated) -> None:
                (rel / relname).write_text(mutated, encoding="utf-8")

            jobs.append(
                _Job(
                    f"M-{i:03d}-{c.operator}-{c.file.stem}-L{c.line}",
                    "syntactic",
                    f"{c.operator} {c.detail}",
                    relname,
                    c.line,
                    [],
                    apply_ast,
                    _diff(original, mutated, relname),
                    None,
                )
            )
        for job in jobs:
            if time.monotonic() - t0 > time_budget_s:
                skipped += 1
                continue
            rel = _copy_release(release_dir, Path(cfg.scratch) if cfg.scratch else None)
            try:
                try:
                    job.apply(rel)
                except ValueError as e:
                    records.append(
                        MutantRecord(
                            mutant_id=job.mid,
                            kind=job.kind,
                            operator=job.operator,
                            file=job.file,
                            line=job.line,
                            diff=str(e),
                            rule_tags=job.tags,
                            status="invalid",
                        )
                    )
                    continue
                mcfg = RunConfig(**{**cfg.__dict__, "release_dir": rel, "concurrent_run": False})
                results = await run_checks(usable, mcfg, k_override=1, fail_fast=True, server=server)
                killed_by = [r.check_id for r in results if r.trials and not passed(r)]
                tags = sorted({t for r in results if r.check_id in killed_by for t in r.covers} | set(job.tags))
                status = "killed" if killed_by else ("equivalent" if job.equivalent else "survived")
                rec = MutantRecord(
                    mutant_id=job.mid,
                    kind=job.kind,
                    operator=job.operator,
                    file=job.file,
                    line=job.line,
                    diff=job.diff,
                    rule_tags=tags,
                    status=status,
                    killed_by=killed_by,
                    equivalence_reason=job.equivalent if status == "equivalent" else None,
                )
                records.append(rec)
                if on_mutant:
                    on_mutant(rec)
            finally:
                shutil.rmtree(rel.parent, ignore_errors=True)
    finally:
        await server.stop()
    return MutationReport(records, len(cands), skipped, time.monotonic() - t0)


def run_mutation_sync(*a, **kw) -> MutationReport:
    return asyncio.run(run_mutation(*a, **kw))
