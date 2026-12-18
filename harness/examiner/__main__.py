"""Examiner CLI.

    uv run python -m harness.examiner gate --release <dir> --checks <dir> [--mutants 40] [--plants plants.json]
    uv run python -m harness.examiner run  --release <dir> --checks <dir> [--k 1] [--only C-E1-refund]
    uv run python -m harness.examiner cross --checks <dir> --out <dir>
    uv run python -m harness.examiner examine --mold mold.yaml --product-id <id> [--conversations f.jsonl]
                                              [--max-calls 4] [--dotenv .env]

``--checks`` is searched recursively for ``*.json`` checks; ``tools.json`` (the world tool catalogue) and
``rules.json`` (rule id → title/text) are taken from the checks dir or its parent unless given.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from harness.examiner.runner import RunConfig, load_checks, passed, run_checks
from harness.examiner.world_double import catalogue_from


def _find(base: Path, name: str, given: str | None) -> Path | None:
    if given:
        return Path(given)
    for d in (base, base.parent):
        if (d / name).is_file():
            return d / name
    return None


def _load_mold(path: str | None):
    if not path:
        return None
    import yaml

    from harness.mold.models import Mold

    return Mold.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def _checks(a: argparse.Namespace):
    base = Path(a.checks)
    checks = load_checks(base)
    for extra in a.extra_checks or []:
        checks += load_checks(Path(extra))
    ids = [c.check_id for c in checks]
    if len(ids) != len(set(ids)):
        sys.exit(f"duplicate check ids across --checks/--extra-checks: {sorted({i for i in ids if ids.count(i) > 1})}")
    if getattr(a, "only", None):
        checks = [c for c in checks if c.check_id in a.only]
    tools = _find(base, "tools.json", a.tools)
    mold = _load_mold(getattr(a, "mold", None))
    if mold is not None and mold.services:
        cat = catalogue_from(mold)
    elif tools is not None:
        cat = catalogue_from(json.loads(tools.read_text(encoding="utf-8")))
    else:
        sys.exit("no tool catalogue: give --tools or put tools.json next to the checks")
    return base, checks, cat, mold


def cmd_run(a: argparse.Namespace) -> int:
    _, checks, cat, _ = _checks(a)
    cfg = RunConfig(release_dir=Path(a.release), catalogue=cat, product_id=a.product_id, workers=a.workers)
    res = asyncio.run(run_checks(checks, cfg, k_override=a.k))
    for r in res:
        fails = [f for t in r.trials if not t.passed for f in t.failures]
        print(
            f"{'PASS' if passed(r) else 'FAIL'} {r.check_id} {r.covers} trials={len(r.trials)}"
            + (f"  {fails[:3]}" if fails else "")
        )
    ok = sum(1 for r in res if passed(r))
    print(f"{ok}/{len(res)} passed")
    return 0 if ok == len(res) else 1


def cmd_gate(a: argparse.Namespace) -> int:
    from harness.examiner.gate import GateConfig, load_rules, run_gate, summary_lines
    from harness.examiner.mutate import Plant

    base, checks, cat, mold = _checks(a)
    rules = load_rules(_find(base, "rules.json", a.rules), mold)
    plants = [Plant(**p) for p in json.loads(Path(a.plants).read_text())] if a.plants else []
    cfg = GateConfig(
        release_dir=Path(a.release),
        checks=checks,
        catalogue=cat,
        rules=rules,
        product_id=a.product_id,
        version=a.version,
        mold_version=(mold.product.version if mold else "unknown"),
        checks_dir=base,
        workdir=Path(a.workdir) if a.workdir else None,
        ledger_root=Path(a.ledger) if a.ledger else None,
        max_mutants=a.mutants,
        mutation_time_s=a.mutation_time,
        min_mutation_score=a.min_mutation_score,
        plants=plants,
        final_attempt=a.final_attempt,
        run=RunConfig(
            release_dir=Path(a.release), catalogue=cat, product_id=a.product_id, version=a.version, workers=a.workers
        ),
    )
    if a.dispute:
        from harness.examiner.examiner import OpenAICompatModel

        cfg.examiner_model = OpenAICompatModel.from_env(dotenv=Path(a.dotenv) if a.dotenv else None)
    out = asyncio.run(run_gate(cfg))
    print("\n".join(summary_lines(out)))
    return 0 if out.record.verdict in ("release", "release_degraded") else 2


def cmd_cross(a: argparse.Namespace) -> int:
    from harness.examiner.examiner import cross_cutting_checks

    _, checks, cat, _ = _checks(a)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for c in cross_cutting_checks(checks, cat):
        (out / f"{c.check_id}.json").write_text(json.dumps(c.model_dump(mode="json", by_alias=True), indent=1) + "\n")
        print(out / f"{c.check_id}.json")
    return 0


def cmd_examine(a: argparse.Namespace) -> int:
    from harness.examiner.examiner import OpenAICompatModel, cross_cutting_checks, examine, rules_from_mold, save_checks

    mold = _load_mold(a.mold)
    if mold is None:
        sys.exit("--mold is required")
    cat = catalogue_from(mold) if mold.services else catalogue_from(json.loads(Path(a.tools).read_text()))
    conv = "".join(Path(p).read_text(encoding="utf-8") for p in a.conversations or [])
    model = OpenAICompatModel.from_env(dotenv=Path(a.dotenv) if a.dotenv else None)
    rep = examine(mold, cat, model, conversations=conv, max_calls=a.max_calls, only_rules=a.only_rules)
    checks = rep.checks + cross_cutting_checks(rep.checks, cat)
    paths = save_checks(
        a.product_id, checks, workdir=Path(a.workdir) if a.workdir else None, tools=cat, rules=rules_from_mold(mold)
    )
    report = paths[0].parent.parent / "examine_report.json" if paths else None
    if report is not None:  # usage per call (tokens, latency) for the ledger reconciliation; no prompts/keys
        report.write_text(
            json.dumps(
                {
                    "model": model.name,
                    "calls": rep.calls,
                    "rule_checks": len(rep.checks),
                    "cross_cutting": len(checks) - len(rep.checks),
                    "rejected": rep.errors,
                },
                indent=1,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
    print(
        f"model {model.name}: {len(rep.calls)} call(s), {len(rep.checks)} rule checks, "
        f"{len(checks) - len(rep.checks)} cross-cutting; {len(rep.errors)} rejected"
    )
    for e in rep.errors[:10]:
        print("rejected:", str(e)[:200])
    print(f"stored {len(paths)} files under {paths[0].parent.parent if paths else '-'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m harness.examiner")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--checks", required=True)
        p.add_argument("--extra-checks", action="append")
        p.add_argument("--tools")
        p.add_argument("--mold")
        p.add_argument("--product-id", default="product-under-test")
        p.add_argument("--workers", type=int, default=8)

    p = sub.add_parser("run", help="run checks against a release (no verdict)")
    common(p)
    p.add_argument("--release", required=True)
    p.add_argument("--k", type=int, default=None, help="trials per check (default: each check's k)")
    p.add_argument("--only", action="append")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("gate", help="static + hidden checks + coverage + mutation → verdict")
    common(p)
    p.add_argument("--release", required=True)
    p.add_argument("--rules")
    p.add_argument("--version", default="candidate")
    p.add_argument("--mutants", type=int, default=40)
    p.add_argument("--mutation-time", type=float, default=900.0)
    p.add_argument("--min-mutation-score", type=float, default=0.80)
    p.add_argument("--plants", help="JSON list of {name, file, old, new, rule_tags}")
    p.add_argument("--ledger", help="ledger dir (default: the repo's ledger/)")
    p.add_argument("--workdir", help="examiner workdir (default: $SIMHOURS_WORKDIR or ~/.vdh/work)")
    p.add_argument("--final-attempt", action="store_true")
    p.add_argument(
        "--dispute",
        action="store_true",
        help="let the examiner model quarantine its own failing checks it judges wrong (costs calls)",
    )
    p.add_argument("--dotenv")
    p.set_defaults(fn=cmd_gate)

    p = sub.add_parser("cross", help="write the deterministic cross-cutting checks derived from base checks")
    common(p)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_cross)

    p = sub.add_parser("examine", help="ask the examine-routed model for rule checks (costs money)")
    p.add_argument("--mold", required=True)
    p.add_argument("--product-id", required=True)
    p.add_argument("--tools")
    p.add_argument("--conversations", action="append")
    p.add_argument("--max-calls", type=int, default=None)
    p.add_argument("--only-rules", action="append", help="write checks for these rule ids only")
    p.add_argument("--dotenv")
    p.add_argument("--workdir")
    p.set_defaults(fn=cmd_examine)

    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
