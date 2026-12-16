"""``vdh`` command line (``uv run vdh …`` or ``python -m harness …``)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

PLANNED = {
    "sim": "Phase 2 (PLAN.md P2.1): local Sim Hours emulator",
    "verify": "Phase 5 (PLAN.md P5.4): full audit verifier (ledger chains are available now via `vdh ledger verify`)",
    "report": "Phase 5 (PLAN.md P5.4): RESULTS/RELEASES/CLAIMS generators",
    "export": "Phase 2 (PLAN.md P2.11): evidence export",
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
    uvicorn.run(build_app(s), host=a.host or s.host, port=a.port or s.port, log_level="info",
                proxy_headers=True, forwarded_allow_ips="*")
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

    bad = 0
    for rep in verify_dir(Path(a.dir)):
        print(f"{'OK  ' if rep.ok else 'FAIL'} {rep.file}: {rep.rows} rows")
        for pr in rep.problems:
            print(f"     - {pr}")
        bad += not rep.ok
    return 1 if bad else 0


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
    lg.add_argument("action", choices=["verify"])
    lg.add_argument("--dir", default=str(REPO_ROOT / "ledger"))
    lg.set_defaults(fn=_cmd_ledger)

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
