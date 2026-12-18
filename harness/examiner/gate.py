"""The release gate (PLAN.md D6): static checks, hidden checks (money pass^3), coverage, mutation → verdict.

Hard requirements (any failure rejects):

* static: no clock reads (``datetime.now``/``utcnow``/``today``, ``date.today``, ``time.time``) and no
  process/network/system access (``subprocess``, ``socket``, ``os.system``…) in domain code, and imports
  only from an allowlist. Applied hard to ``app/domain/**``; on a release without a domain package the
  findings are reported as advisory (the plumbing and the policy share files there);
* every money check passes pass^k (k ≥ 3) plus its concurrent-duplicate run;
* every cross-cutting, negative and boundary check passes;
* every active rule has at least one passing check;
* every planted (semantic) mutant is killed, and the syntactic mutation score ≥ ``min_mutation_score``
  (hard with a domain package; advisory otherwise, like static).

Soft: positive/precedence/post-change outcome checks ≥ 95 %. A soft miss rejects unless
``final_attempt`` (the build loop has no time left), which gives ``release_degraded``.

Feedback for the builder is RULE-LEVEL ONLY: failing rule ids with a hint from the mold rule text, and
static findings. Never check ids, fixtures, expected values or canaries.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.examiner.examiner import CROSS_CUTTING, ExaminerModel, assert_separate, dispute, examiner_dir
from harness.examiner.models import Check, CheckResult, GateRecord, StaticFinding
from harness.examiner.mutate import PLUMBING, MutationReport, Plant, run_mutation, target_files
from harness.examiner.runner import RunConfig, passed, run_checks
from harness.examiner.world_double import ToolSpec
from harness.jsonutil import canonical, new_id, sha256_hex
from harness.ledger.models import GateSummary, MutationSummary
from harness.ledger.writer import Ledger

log = logging.getLogger("vdh.examiner.gate")
REPO_ROOT = Path(__file__).resolve().parents[2]

CLOCK_CALLS = {
    ("datetime", "now"),
    ("datetime", "utcnow"),
    ("datetime", "today"),
    ("date", "today"),
    ("time", "time"),
    ("time", "time_ns"),
}
BANNED_CALLS = {("os", "system"), ("os", "popen"), ("os", "fork"), ("os", "exec"), ("os", "spawnv")}
BANNED_MODULES = {
    "subprocess",
    "socket",
    "ctypes",
    "multiprocessing",
    "requests",
    "httpx",
    "urllib",
    "http",
    "aiohttp",
    "shutil",
    "pty",
    "asyncio.subprocess",
}
ALLOWED_IMPORTS = {
    "__future__",
    "abc",
    "collections",
    "copy",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "fractions",
    "functools",
    "hashlib",
    "itertools",
    "json",
    "logging",
    "math",
    "operator",
    "re",
    "statistics",
    "string",
    "textwrap",
    "typing",
    "zoneinfo",
    "unicodedata",
    "uuid",
    "pydantic",
    "app",
    "kernel",
    "domain",
}
HARD_CLASSES = {
    "negative",
    "boundary",
    "dup_request",
    "dup_event",
    "concurrent_dup",
    "outage_recover",
    "outage_deferred",
    "resend_new_id",
    "injection",
    "missing_identification",
    "unknown_kind",
}
SOFT_PASS_RATE = 0.95


# ---------------------------------------------------------------- static ------------------------
def _dotted(node: ast.AST) -> tuple[str, ...]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return tuple(reversed(parts))


def static_scan(files: list[Path], root: Path) -> dict[str, list[str]]:
    """{'clock': [...], 'imports': [...]} human-readable hits (file:line what)."""
    hits: dict[str, list[str]] = {"clock": [], "imports": []}
    for f in files:
        rel = f.relative_to(root)
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError as e:
            hits["imports"].append(f"{rel}: does not parse ({e.msg})")
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                d = _dotted(n.func)
                if len(d) >= 2 and d[-2:] in CLOCK_CALLS:
                    hits["clock"].append(f"{rel}:{n.lineno} {'.'.join(d)}()")
                if (len(d) >= 2 and (d[-2], d[-1]) in BANNED_CALLS) or (d and d[-1] in ("__import__", "eval", "exec")):
                    hits["imports"].append(f"{rel}:{n.lineno} {'.'.join(d)}()")
            elif isinstance(n, ast.Import | ast.ImportFrom):
                if isinstance(n, ast.ImportFrom) and n.level:
                    continue  # relative import inside the package
                names = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]
                for m in names:
                    top = m.split(".")[0]
                    if m in BANNED_MODULES or top in BANNED_MODULES or top not in ALLOWED_IMPORTS:
                        hits["imports"].append(f"{rel}:{n.lineno} import {m}")
    return hits


def static_checks(release_dir: Path) -> tuple[list[StaticFinding], bool]:
    """Findings, and whether they are hard (the release has ``app/domain``)."""
    rel = Path(release_dir)
    hard = (rel / "app" / "domain").is_dir()
    files = target_files(rel)
    hits = static_scan(files, rel)
    scope = "app/domain" if hard else f"app/* minus {sorted(PLUMBING)} (advisory: no app/domain package)"
    out = []
    for rule, key, what in (
        ("no_clock_in_domain", "clock", "clock reads"),
        ("import_allowlist", "imports", "imports/calls outside the allowlist"),
    ):
        h = hits[key]
        ok = not h or not hard
        detail = f"{scope}: " + ("none" if not h else f"{len(h)} {what}: " + "; ".join(h[:8]))
        out.append(StaticFinding(rule=rule, ok=ok, detail=detail[:1500]))
    return out, hard


# ---------------------------------------------------------------- feedback ----------------------
def _first_sentence(text: str) -> str:
    t = " ".join(text.split())
    for sep in (". ", "; "):
        if sep in t:
            return t.split(sep)[0] + "."
    return t[:200]


def rule_feedback(failing_rules: list[str], rules: dict[str, dict[str, str]]) -> list[str]:
    out = []
    for r in failing_rules:
        if r in CROSS_CUTTING:
            out.append(f"{r}: {CROSS_CUTTING[r]}")
        elif r in rules:
            title = rules[r].get("title") or r
            out.append(f"{r} ({title}): behaviour does not match the rule. Rule: {_first_sentence(rules[r]['text'])}")
        else:
            out.append(f"{r}: behaviour does not match this rule.")
    return out


def _detail_feedback(failing: list[CheckResult], by_id: dict[str, Check]) -> list[str]:
    """What a failing examiner check expected and what the app did, without the check id or canary.
    The examiner can be wrong: the builder judges each line against the mold and keeps correct code."""
    out = []
    for r in failing[:12]:
        c = by_id[r.check_id]
        t = next((t for t in r.trials if not t.passed), None)
        if t is None:
            continue
        did = "; ".join(f"{o.get('tool')}({_short_args(o.get('args'))})" for o in (t.observed or [])[:6]) or "no calls"
        out.append(
            f"{'/'.join(c.covers)} [examiner scenario: {c.rationale[:220]}] expected: "
            f"{' | '.join(f[:160] for f in t.failures[:3])}; the app did: {did}"
        )
    return out


def _short_args(a: Any) -> str:
    if not isinstance(a, dict):
        return ""
    keep = {
        k: v for k, v in a.items() if k not in ("idempotency_key", "text", "reason") and not isinstance(v, dict | list)
    }
    return ", ".join(f"{k}={v}" for k, v in list(keep.items())[:5])


def _safe_feedback(lines: list[str], checks: list[Check]) -> list[str]:
    """Belt and braces: drop any line that mentions a check id or canary."""
    banned = {c.check_id for c in checks} | {c.canary for c in checks} | {"VDH-CANARY"}
    return [ln for ln in lines if not any(b in ln for b in banned)]


# ---------------------------------------------------------------- gate --------------------------
@dataclass
class GateConfig:
    release_dir: Path
    checks: list[Check]
    catalogue: dict[str, ToolSpec]
    rules: dict[str, dict[str, str]] = field(default_factory=dict)  # id → {title, text}
    product_id: str = "product"
    version: str = "candidate"
    mold_version: str = "unknown"
    checks_dir: Path | None = None
    workdir: Path | None = None  # examiner records go to <workdir>/examiner/<product>/
    ledger_root: Path | None = None  # default: <repo>/ledger
    stage_run_id: str | None = None
    checks_commit: str | None = None
    max_mutants: int = 40
    mutation_time_s: float = 900.0
    min_mutation_score: float = 0.80
    plants: list[Plant] = field(default_factory=list)
    final_attempt: bool = False
    # Model-written checks proved unreliable in rehearsal (wrong fees, wrong statuses) and the dispute
    # step could not clear them. When True they advise and feed the builder; they never block a release.
    model_checks_advisory: bool = True
    run: RunConfig | None = None
    examiner_model: ExaminerModel | None = None  # disputes failing model-written checks (never sees code)
    dispute_limit: int = 8


@dataclass
class GateOutcome:
    record: GateRecord
    record_path: Path
    mutation: MutationReport | None
    mutation_path: Path | None


def release_fingerprint(release_dir: Path) -> str:
    rel = Path(release_dir).resolve()
    try:
        top = subprocess.run(
            ["git", "-C", str(rel), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
        if top and Path(top).resolve() == rel:
            sha = subprocess.run(
                ["git", "-C", str(rel), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10, check=False
            ).stdout.strip()
            if sha:
                return sha
    except (OSError, subprocess.SubprocessError):
        pass
    h = hashlib.sha256()
    for p in sorted(rel.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".db", ".log"):
            h.update(str(p.relative_to(rel)).encode() + b"\0" + p.read_bytes() + b"\0")
    return "tree:" + h.hexdigest()[:40]


def check_set_sha(checks: list[Check]) -> str:
    return sha256_hex(
        canonical(sorted((c.model_dump(mode="json", by_alias=True) for c in checks), key=lambda d: d["check_id"]))
    )


async def run_gate(cfg: GateConfig) -> GateOutcome:
    started = datetime.now(UTC)
    rel = Path(cfg.release_dir).resolve()
    if cfg.checks_dir is not None:
        assert_separate(cfg.checks_dir, rel)
    run_cfg = cfg.run or RunConfig(
        release_dir=rel, catalogue=cfg.catalogue, product_id=cfg.product_id, version=cfg.version
    )
    run_cfg.release_dir = rel
    reasons: list[str] = []
    feedback: list[str] = []

    # 1. static
    static, static_hard = static_checks(rel)
    for f in static:
        if not f.ok:
            reasons.append(f"static {f.rule}: {f.detail[:300]}")
            feedback.append(f"Static ({f.rule}): {f.detail[:600]}")
        elif not static_hard and "none" not in f.detail:
            reasons.append(f"advisory static {f.rule}: {f.detail[:200]}")

    # 2. hidden checks
    all_results: list[CheckResult] = await run_checks(cfg.checks, run_cfg)
    by_id = {c.check_id: c for c in cfg.checks}
    quarantined = _disputes(cfg, [r for r in all_results if not passed(r)], by_id)
    for cid, why in quarantined.items():
        reasons.append(f"quarantined examiner check covering {by_id[cid].covers}: {why}")
    failing_ids = {r.check_id for r in all_results if not passed(r)}
    for r in all_results:  # a derived check whose base fails says nothing new: the base failure already counts
        c = by_id[r.check_id]
        if (
            r.check_id in failing_ids
            and c.origin == "template"
            and c.derived_from in failing_ids
            and r.check_id not in quarantined
        ):
            quarantined[r.check_id] = "its base check fails too"
    results = [r for r in all_results if r.check_id not in quarantined]
    gate_checks = [c for c in cfg.checks if c.check_id not in quarantined]
    failing = [r for r in results if not passed(r)]

    def advisory(r: CheckResult) -> bool:
        return cfg.model_checks_advisory and by_id[r.check_id].origin == "model"

    hard_fail = [r for r in failing if not advisory(r) and (r.money or by_id[r.check_id].cls in HARD_CLASSES)]
    advisory_fail = [r for r in failing if advisory(r)]
    if advisory_fail:
        reasons.append(f"{len(advisory_fail)} model-written check(s) failed (advisory)")
        feedback += _detail_feedback(advisory_fail, by_id)
    soft = [r for r in results if not advisory(r) and not (r.money or by_id[r.check_id].cls in HARD_CLASSES)]
    soft_rate = (sum(1 for r in soft if passed(r)) / len(soft)) if soft else 1.0
    if hard_fail:
        reasons.append(f"{len(hard_fail)} hard check(s) failed (money pass^k, cross-cutting, negative, boundary)")
    soft_missed = soft_rate < SOFT_PASS_RATE
    if soft_missed:
        reasons.append(f"outcome checks pass rate {soft_rate:.2f} < {SOFT_PASS_RATE}")
    failing_rules = list(dict.fromkeys(r for res in failing for r in res.covers))
    feedback += rule_feedback(failing_rules, cfg.rules)

    # 3. coverage
    coverage: dict[str, list[str]] = {}
    for res in results:
        for r in res.covers:
            coverage.setdefault(r, [])
            if passed(res):
                coverage[r].append(res.check_id)
    active = list(cfg.rules) or sorted({r for c in cfg.checks for r in c.covers if r not in CROSS_CUTTING})
    uncovered = [r for r in active if not coverage.get(r)]
    if uncovered:
        reasons.append(f"{'advisory: ' if cfg.model_checks_advisory else ''}rules without a passing check: {uncovered}")
    money_k = min((len([t for t in r.trials if not t.label]) for r in results if r.money), default=0)

    # 4. mutation (only meaningful once the checks pass)
    mutation: MutationReport | None = None
    score: float | None = None
    semantic_ok: bool | None = None
    mutation_hard = (rel / "app" / "domain").is_dir()
    if (cfg.max_mutants > 0 or cfg.plants) and not hard_fail:
        passing_ids = {r.check_id for r in results if passed(r)}
        mutation = await run_mutation(
            rel,
            [c for c in gate_checks if c.check_id in passing_ids],
            run_cfg,
            max_mutants=cfg.max_mutants,
            time_budget_s=cfg.mutation_time_s,
            plants=cfg.plants,
        )
        score = mutation.score("syntactic")
        sem = [m for m in mutation.mutants if m.kind == "semantic" and m.status in ("killed", "survived")]
        semantic_ok = all(m.status == "killed" for m in sem) if sem else None
        if semantic_ok is False:
            reasons.append("planted mutant(s) survived: " + ", ".join(m.operator for m in sem if m.status != "killed"))
        for m in mutation.mutants:
            if m.status == "equivalent":
                reasons.append(f"listed as equivalent (excluded from the score): {m.operator}: {m.equivalence_reason}")
        if score is not None and score < cfg.min_mutation_score:
            tag = "" if mutation_hard and not cfg.model_checks_advisory else "advisory: "
            reasons.append(f"{tag}mutation score {score:.2f} < {cfg.min_mutation_score}")
    elif hard_fail:
        reasons.append("mutation testing skipped: hidden checks fail")

    mutation_blocks = mutation_hard and not cfg.model_checks_advisory
    hard_ok = (
        not hard_fail
        and (not uncovered or cfg.model_checks_advisory)
        and all(f.ok for f in static)
        and semantic_ok is not False
        and (score is None or score >= cfg.min_mutation_score or not mutation_blocks)
    )
    clean = not advisory_fail and not uncovered and not soft_missed
    if hard_ok and clean:
        verdict = "release"
    elif hard_ok and (cfg.final_attempt or cfg.model_checks_advisory):
        verdict = "release_degraded"
    else:
        verdict = "reject"
    if verdict == "release" and not reasons:
        reasons.append("all hard and soft requirements met")

    gate_id = new_id("gate")
    record = GateRecord(
        gate_id=gate_id,
        product_id=cfg.product_id,
        version=cfg.version,
        commit_sha=release_fingerprint(rel),
        mold_version=cfg.mold_version,
        checks_commit=cfg.checks_commit,
        check_set_sha256=check_set_sha(cfg.checks),
        started_at=started,
        ended_at=datetime.now(UTC),
        static=static,
        results=all_results,
        rule_coverage=coverage,
        uncovered_rules=uncovered,
        money_checks_k=money_k,
        mutation_score=Decimal(f"{score:.4f}") if score is not None else None,
        semantic_mutants_killed=semantic_ok,
        verdict=verdict,
        reasons=reasons,
        feedback_to_builder=_safe_feedback(feedback, cfg.checks) if verdict != "release" else [],
    )

    # 5. records: examiner-side files + ledger rows
    edir = examiner_dir(cfg.product_id, cfg.workdir)
    gdir = edir / "gates"
    gdir.mkdir(exist_ok=True)
    record_path = gdir / f"{cfg.version}-{gate_id}.json"
    record_path.write_text(json.dumps(record.model_dump(mode="json"), indent=1) + "\n", encoding="utf-8")
    ledger = Ledger(cfg.ledger_root or REPO_ROOT / "ledger")
    stage_run_id = cfg.stage_run_id or new_id("sr")
    mutation_path = None
    if mutation is not None:
        mdir = edir / "mutation" / cfg.version
        mdir.mkdir(parents=True, exist_ok=True)
        mutation_path = mdir / f"{gate_id}.json"
        mutation_path.write_text(
            json.dumps(
                {
                    "product_id": cfg.product_id,
                    "version": cfg.version,
                    "score": score,
                    "candidates_total": mutation.candidates_total,
                    "skipped_for_time": mutation.skipped_for_time,
                    "duration_s": round(mutation.duration_s, 1),
                    "hard": mutation_hard,
                    "mutants": [m.model_dump(mode="json") for m in mutation.mutants],
                },
                indent=1,
            )
            + "\n",
            encoding="utf-8",
        )
        sem_all = [m for m in mutation.mutants if m.kind == "semantic" and m.status != "invalid"]
        ledger.append(
            MutationSummary(
                mutation_run_id=new_id("mut"),
                stage_run_id=stage_run_id,
                product_id=cfg.product_id,
                version=cfg.version,
                total=len(mutation.mutants),
                killed=mutation.killed,
                survived=mutation.survived,
                equivalent=sum(1 for m in mutation.mutants if m.status == "equivalent"),
                semantic_total=len(sem_all),
                semantic_killed=sum(1 for m in sem_all if m.status == "killed"),
                report_path=str(mutation_path),
            )
        )
    ledger.append(
        GateSummary(
            gate_id=gate_id,
            stage_run_id=stage_run_id,
            product_id=cfg.product_id,
            version=cfg.version,
            commit_sha=record.commit_sha,
            checks_commit=cfg.checks_commit,
            verdict=verdict,
            rules_total=len(active),
            rules_covered=len(active) - len(uncovered),
            checks_total=len(results),
            checks_passed=sum(1 for r in results if passed(r)),
            money_checks_k=money_k,
            mutation_score=record.mutation_score,
            record_path=str(record_path),
        )
    )
    return GateOutcome(record, record_path, mutation, mutation_path)


def _disputes(cfg: GateConfig, failing: list[CheckResult], by_id: dict[str, Check]) -> dict[str, str]:
    """Failing model-written checks the examiner itself judges wrong (and checks derived from them)."""
    out: dict[str, str] = {}
    if cfg.examiner_model is None:
        return out
    calls = 0
    for r in failing:
        c = by_id[r.check_id]
        if c.origin != "model" or calls >= cfg.dispute_limit:
            continue
        verdict, why = dispute(c, r, cfg.rules, cfg.examiner_model)
        calls += 1
        if verdict == "check_wrong":
            out[c.check_id] = why
    for r in failing:
        c = by_id[r.check_id]
        if c.origin == "template" and c.derived_from in out:
            out[c.check_id] = f"derived from a quarantined check ({out[c.derived_from][:120]})"
    return out


def load_rules(path: Path | None = None, mold: Any = None) -> dict[str, dict[str, str]]:
    if mold is not None:
        from harness.examiner.examiner import rules_from_mold

        return rules_from_mold(mold)
    if path is not None and path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: (v if isinstance(v, dict) else {"title": k, "text": str(v)}) for k, v in data.items()}
    return {}


def summary_lines(out: GateOutcome) -> list[str]:
    r = out.record
    total = len(r.results)
    ok = sum(1 for x in r.results if passed(x))
    lines = [
        f"verdict: {r.verdict}",
        f"checks: {ok}/{total} passed (money pass^{r.money_checks_k} + concurrent)",
        f"rules covered: {len(r.rule_coverage) - len([k for k, v in r.rule_coverage.items() if not v])}, "
        f"uncovered: {r.uncovered_rules}",
    ]
    if out.mutation is not None:
        m = out.mutation
        sem = [x for x in m.mutants if x.kind == "semantic" and x.status != "invalid"]
        lines.append(
            f"mutation: score {r.mutation_score} ({m.killed} killed / {m.survived} survived of "
            f"{len(m.mutants)}; {m.candidates_total} candidates); planted killed "
            f"{sum(1 for x in sem if x.status == 'killed')}/{len(sem)}"
        )
    lines += [f"reason: {x}" for x in r.reasons]
    lines += [f"feedback: {x}" for x in r.feedback_to_builder]
    lines.append(f"record: {out.record_path}")
    return lines


if __name__ == "__main__":  # pragma: no cover
    sys.exit("use: python -m harness.examiner gate ...")
