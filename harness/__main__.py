"""``vdh`` command line (``uv run vdh …`` or ``python -m harness …``)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

PLANNED = {
    "sim": "Phase 2 (PLAN.md P2.1): local Sim Hours emulator",
    "explain": "Phase 2 (PLAN.md P2.11): per-delivery trace",
    "routing": "Phase 5 (PLAN.md P5.1): routing changes CLI",
    "mold": "Phase 2 (PLAN.md P2.4): mold validate/diff",
}


def _cmd_doctor(a: argparse.Namespace) -> int:
    from harness import doctor
    from harness.config import get_settings

    s = get_settings()
    ok = True
    if a.what in ("config", "all"):
        ok &= doctor.check_config(s)
    if a.what in ("models", "all"):
        ok &= doctor.check_models(s, live=a.live, ledger_dir=Path(a.ledger_dir))
    if a.what == "github":  # side effects: never part of "all"
        ok &= doctor.check_github(s, post_submission=a.post_submission)
    if a.what == "isolation":  # read-only GitHub probes; writes an evidence file
        ok &= doctor.check_isolation(s, post_submission=a.post_submission)
    return 0 if ok else 1


def _cmd_serve(a: argparse.Namespace) -> int:
    import logging

    import uvicorn

    from harness.config import get_settings
    from harness.frontdoor.server import build_app

    s = get_settings()
    problems = s.problems_for("serve")
    if problems:
        for pr in problems:
            print(f"cannot serve: {pr}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per relay poll otherwise
    uvicorn.run(
        build_app(s),
        host=a.host or s.host,
        port=a.port or s.port,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    return 0


def _cmd_schemas(a: argparse.Namespace) -> int:
    from harness.schemas import check_drift, export_all

    out = Path(a.out)
    if a.action == "export":
        for p in export_all(out):
            print(p.relative_to(REPO_ROOT) if p.is_relative_to(REPO_ROOT) else p)
        return 0
    problems = check_drift(out)
    for pr in problems:
        print(f"schema drift: {pr}")
    return 1 if problems else 0


def _cmd_ledger(a: argparse.Namespace) -> int:
    from harness.ledger.writer import verify_dir

    if a.action == "import-runtime":
        from harness.config import get_settings
        from harness.ledger.runtime_import import import_all

        for r in import_all(get_settings().workdir / "products", Path(a.dir), a.product):
            if r.seen:
                print(f"{r.product_id}: {r.seen} app calls, {r.added} added, {r.skipped_existing} already in ledger")
        return 0

    bad = 0
    for rep in verify_dir(Path(a.dir)):
        print(f"{'OK  ' if rep.ok else 'FAIL'} {rep.file}: {rep.rows} rows")
        for pr in rep.problems:
            print(f"     - {pr}")
        bad += not rep.ok
    return 1 if bad else 0


def _cmd_verify(a: argparse.Namespace) -> int:
    from harness.ledger.stages import verify_ledger

    chk = verify_ledger(Path(a.dir))
    for line in chk.info:
        print(f"     {line}")
    for w in chk.warnings:
        print(f"WARN {w}")
    for pr in chk.problems:
        print(f"FAIL {pr}")
    print(
        "OK   ledger invariants hold (hash chains; stage totals = sum of model calls)"
        if chk.ok
        else f"FAIL {len(chk.problems)} problem(s)"
    )
    return 0 if chk.ok else 1


def _cmd_export(a: argparse.Namespace) -> int:
    from harness.reports.exports import export_deliveries

    kw = {}
    if a.db:
        kw["db_path"] = Path(a.db)
    if a.relay_log:
        kw["relay_log"] = Path(a.relay_log)
    for run in a.sim_run:
        p = export_deliveries(run, out_dir=Path(a.out), **kw)
        print(p.relative_to(REPO_ROOT) if p.is_relative_to(REPO_ROOT) else p)
    return 0


def _cmd_report(a: argparse.Namespace) -> int:
    from harness.config import get_settings
    from harness.reports.docs import releases_md, results_md

    if a.what == "releases":
        db = Path(a.db) if a.db else get_settings().workdir / "harness.db"
        text = releases_md(
            ledger_root=Path(a.ledger_dir),
            db_path=db,
            harness_repo_url=get_settings().harness_repo_url or None,
            products=a.product or None,
            sim_runs=a.sim_run or None,
        )
        out = REPO_ROOT / "RELEASES.md"
    else:
        text = results_md(ledger_root=Path(a.ledger_dir), deliveries_dir=REPO_ROOT / "deliveries")
        out = REPO_ROOT / "RESULTS.md"
    out = Path(a.out) if a.out else out
    if a.check:
        same = out.exists() and out.read_text(encoding="utf-8") == text
        print(f"{'OK  ' if same else 'FAIL'} {out.name} {'matches' if same else 'differs from'} a fresh render")
        return 0 if same else 1
    out.write_text(text, encoding="utf-8")
    print(out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vdh", description="Verified Delivery Harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="readiness checks")
    d.add_argument("what", choices=["config", "models", "github", "isolation", "all"], nargs="?", default="config")
    d.add_argument("--live", action="store_true", help="models: make one tiny call per route")
    d.add_argument(
        "--post-submission",
        action="store_true",
        help="github/isolation: the checks repo may be public now; pass only with a saved pre-submission "
        "'verified' record in runs/isolation/",
    )
    d.add_argument("--ledger-dir", default=str(REPO_ROOT / "ledger"))
    d.set_defaults(fn=_cmd_doctor)

    sv = sub.add_parser("serve", help="run the MCP front door (Factory contract v1)")
    sv.add_argument("--host", default=None)
    sv.add_argument("--port", type=int, default=None)
    sv.set_defaults(fn=_cmd_serve)

    s = sub.add_parser("schemas", help="export/check JSON Schemas from the pydantic models")
    s.add_argument("action", choices=["export", "check"])
    s.add_argument("--out", default=str(REPO_ROOT / "schemas"))
    s.set_defaults(fn=_cmd_schemas)

    lg = sub.add_parser("ledger", help="ledger tools")
    lg.add_argument("action", choices=["verify", "import-runtime"])
    lg.add_argument("--dir", default=str(REPO_ROOT / "ledger"))
    lg.add_argument("--product", action="append", help="import-runtime: product id prefix filter (repeatable)")
    lg.set_defaults(fn=_cmd_ledger)

    vf = sub.add_parser("verify", help="audit checks (now: ledger invariants)")
    vf.add_argument("what", choices=["ledger"])
    vf.add_argument("--dir", default=str(REPO_ROOT / "ledger"))
    vf.set_defaults(fn=_cmd_verify)

    ex = sub.add_parser("export", help="evidence export: deliveries/<sim_run_id>.jsonl (+ .md)")
    ex.add_argument("--sim-run", action="append", required=True, help="Sim Hours run id (repeatable)")
    ex.add_argument("--db", default=None, help="harness.db (default $SIMHOURS_WORKDIR/harness.db, opened read-only)")
    ex.add_argument("--relay-log", default=None)
    ex.add_argument("--out", default=str(REPO_ROOT / "deliveries"))
    ex.set_defaults(fn=_cmd_export)

    rp = sub.add_parser("report", help="generate RELEASES.md / RESULTS.md from the ledger")
    rp.add_argument("what", choices=["releases", "results"])
    rp.add_argument("--ledger-dir", default=str(REPO_ROOT / "ledger"))
    rp.add_argument("--db", default=None)
    rp.add_argument("--product", action="append", help="releases: product id prefix filter (repeatable)")
    rp.add_argument("--sim-run", action="append", help="releases: Sim Hours run filter (repeatable)")
    rp.add_argument("--out", default=None)
    rp.add_argument("--check", action="store_true", help="exit 1 if the file differs from a fresh render")
    rp.set_defaults(fn=_cmd_report)

    for name, where in PLANNED.items():
        sp = sub.add_parser(name, help=f"[planned] {where}")
        sp.add_argument("rest", nargs=argparse.REMAINDER)
        sp.set_defaults(fn=lambda a, where=where: (print(f"not implemented yet: {where}", file=sys.stderr), 2)[1])
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
