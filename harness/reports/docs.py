"""Generated evidence docs: RELEASES.md and RESULTS.md (PLAN.md D8, D5 invariant 2).

Every figure is computed from files (ledger JSONL, ``deliveries/*.jsonl``, ``harness.db`` read-only),
never typed by hand, and carries an ``<!-- fig:<id> -->`` anchor so CLAIMS.md can cite it. Output is
deterministic (sorted, no generation timestamp), so ``vdh report results --check`` can require the
committed file to be byte-identical to a fresh render.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.jsonutil import money
from harness.ledger.models import GateSummary, ModelCall, RoutingChange, StageRun
from harness.ledger.writer import Ledger
from harness.reports.exports import _pct, open_ro

REPO_ROOT = Path(__file__).resolve().parents[2]

COST_BASIS_LEGEND = [
    ("gateway_reported", "the provider or gateway returned the charged cost in its response"),
    (
        "price_table",
        "tokens × `config/prices.yaml` (each row cites its source URL and date; `price_ref` names the file sha)",
    ),
    (
        "subscription_notional",
        "Claude Code CLI `total_cost_usd` under a subscription login: the API-list equivalent, not cash spent",
    ),
    ("free_tier", "free-tier endpoint: cost 0 by construction, tokens are real"),
    ("mixed", "stage rows only: calls with different paid bases; see `ledger/model_calls.jsonl`"),
    ("none", "no model involved"),
    ("unknown", "the cost could not be determined: shown as unknown, never estimated"),
]


def _ts(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def _usd(d: Decimal | None) -> str:
    return "unknown" if d is None else f"${money(d)}"


def _anchor(fig: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in fig)
    return f"<!-- fig:{safe} -->"


def _cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


class _Costs:
    """Sum of costs where unknown stays visible: ``known`` total plus a count of unknown rows."""

    def __init__(self) -> None:
        self.known = Decimal(0)
        self.unknown = 0
        self.bases: set[str] = set()

    def add(self, cost: Any, basis: str | None) -> None:
        if basis:
            self.bases.add(basis)
        if cost is None:
            self.unknown += 1
        else:
            self.known += Decimal(str(cost))

    def __str__(self) -> str:
        s = f"${money(self.known)}"
        return s + (f" + {self.unknown} unknown" if self.unknown else "")

    def basis(self) -> str:
        return ", ".join(sorted(self.bases)) or "-"


# ------------------------------------------------------------------------------- RELEASES.md ------
def _gate_label(g: dict[str, Any] | None) -> str | None:
    """The gate record's verdict with its hidden-check count, e.g. `release_degraded 22/81`."""
    if not g:
        return None
    total = g.get("checks_total")
    return f"{g['verdict']} {g.get('checks_passed')}/{total}" if total else str(g["verdict"])


def release_rows(*, ledger_root: Path, db_path: Path | None) -> list[dict[str, Any]]:
    led = Ledger(ledger_root)
    gates: dict[tuple[str, str], dict[str, Any]] = {}
    gate_at: dict[tuple[str, str, str], dict[str, Any]] = {}  # (product, version, commit) -> last gate on it
    for g in led.read(GateSummary):
        gates[(g["product_id"], g["version"])] = g  # last one wins
        if g.get("commit_sha"):
            gate_at[(g["product_id"], g["version"], g["commit_sha"])] = g
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    # The commit a version was released from, when harness.db has none: a change.fast stage row (params-only
    # release) or the last gate record of that version that let it out (release / release_degraded).
    ledger_commit: dict[tuple[str, str], str] = {}
    for g in led.read(GateSummary):
        if g.get("commit_sha") and str(g.get("verdict") or "").startswith("release"):
            ledger_commit[(g["product_id"], g["version"])] = g["commit_sha"]
    for s in led.read(StageRun):
        if s.get("commit_sha") and "step change.fast" in (s.get("note") or ""):
            ledger_commit[(s.get("product_id") or "", s.get("product_version") or "")] = s["commit_sha"]
    for s in led.read(StageRun):
        if s.get("stage") != "deploy" or s.get("outcome") != "ok":
            continue
        key = (s.get("product_id") or "", s.get("product_version") or "")
        repo = next((a[5:] for a in s.get("artifacts", []) if a.startswith("repo:")), None)
        g = gates.get(key)
        rows.append(
            {
                "product_id": key[0],
                "version": key[1],
                "commit_sha": s.get("commit_sha"),
                "repo": repo,
                "released_at": s.get("ended_at"),
                "sim_run_id": s.get("sim_run_id"),
                "gate": _gate_label(g),
                "source": f"ledger stage_run {s['stage_run_id']}",
                "order_id": s.get("order_id"),
            }
        )
        seen.add(key)
    if db_path and Path(db_path).is_file():
        db = open_ro(db_path)
        try:
            orders = {}
            product_repo: dict[str, str] = {}  # product id -> its own repo URL, from any of its release records
            for o in db.execute(
                "SELECT order_id, run_id, kind, product_id, release_json FROM orders WHERE release_json IS NOT NULL"
            ):
                rel = json.loads(o["release_json"])
                orders[(rel.get("product_id") or o["product_id"], rel.get("version"))] = (dict(o), rel)
                if str(rel.get("repo_url") or "").startswith("https://"):
                    product_repo[rel.get("product_id") or o["product_id"]] = rel["repo_url"]
            for v in db.execute(
                "SELECT v.*, p.sim_run_id AS p_run FROM versions v "
                "LEFT JOIN products p USING(product_id) ORDER BY v.started_at"
            ):
                key = (v["product_id"], v["version"])
                if key in seen or v["started_at"] is None:
                    continue
                o, rel = orders.get(key, ({}, {}))
                commit = v["commit_sha"] or rel.get("commit_sha") or ledger_commit.get(key)
                repo = product_repo.get(key[0]) or ("harness" if commit else None)
                g = gate_at.get((key[0], key[1], commit or ""))
                rows.append(
                    {
                        "product_id": key[0],
                        "version": key[1],
                        "commit_sha": commit,
                        "repo": repo,
                        "released_at": v["started_at"],
                        "sim_run_id": o.get("run_id") or v["p_run"],
                        "gate": _gate_label(g),
                        "source": "harness.db versions (no deploy stage row)",
                        "order_id": o.get("order_id"),
                    }
                )
                seen.add(key)
        finally:
            db.close()
    rows.sort(key=lambda r: (r["released_at"] or "", r["product_id"], r["version"]))
    return rows


def releases_md(
    *,
    ledger_root: Path | None = None,
    db_path: Path | None = None,
    out: Path | None = None,
    harness_repo_url: str | None = None,
    products: list[str] | None = None,
    sim_runs: list[str] | None = None,
) -> str:
    from harness.ledger.stages import default_ledger_root

    rows = release_rows(ledger_root=Path(ledger_root or default_ledger_root()), db_path=db_path)
    if products:
        rows = [r for r in rows if any(r["product_id"].startswith(p) for p in products)]
    if sim_runs:
        rows = [r for r in rows if r["sim_run_id"] in sim_runs]
    lines = [
        "# Releases",
        "",
        "Generated by `vdh report releases` from `ledger/stage_runs.jsonl` (`deploy` stage runs with outcome "
        "`ok`) and, for releases made before the ledger existed, from `harness.db` (`versions` + the order's "
        "release record). Do not edit by hand.",
        "",
        "`repo = harness` means the version was built from a template in this repo, with no product repo: the "
        "commit is this repo's commit at build time.",
        "",
        "| product | version | commit | repo | released at (UTC) | Sim Hours run | order | gate | source |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        sha = r["commit_sha"]
        if sha and r["repo"] == "harness" and harness_repo_url:
            commit = f"[`{sha[:10]}`]({harness_repo_url.rstrip('/')}/commit/{sha})"
        elif sha and r["repo"] and r["repo"].startswith("https://"):
            commit = f"[`{sha[:10]}`]({r['repo'].rstrip('/')}/commit/{sha})"
        else:
            commit = f"`{sha[:10]}`" if sha else "-"
        fig = _anchor(f"release.{r['product_id']}.{r['version']}")
        lines.append(
            f"| {fig} `{r['product_id']}` | {r['version']} | {commit} | {r['repo'] or '-'} | {r['released_at']} | "
            f"`{r['sim_run_id'] or '-'}` | `{r['order_id'] or '-'}` | {r['gate'] or 'none recorded'} | "
            f"{_cell(r['source'])} |"
        )
    if not rows:
        lines.append("| - | - | - | - | - | - | - | - | no releases recorded |")
    text = "\n".join(lines) + "\n"
    if out:
        Path(out).write_text(text, encoding="utf-8")
    return text


# ------------------------------------------------------------------------------- RESULTS.md -------
def results_md(
    *,
    ledger_root: Path | None = None,
    deliveries_dir: Path | None = None,
    out: Path | None = None,
) -> str:
    from harness.ledger.stages import default_ledger_root

    led = Ledger(Path(ledger_root or default_ledger_root()))
    deliveries_dir = Path(deliveries_dir or REPO_ROOT / "deliveries")
    stages = led.read(StageRun)
    calls = led.read(ModelCall)
    changes = led.read(RoutingChange)
    L: list[str] = [
        "# Results",
        "",
        "Generated by `vdh report results` from `ledger/*.jsonl` and `deliveries/*.jsonl`. Every figure "
        "carries an `<!-- fig:<id> -->` anchor. Do not edit by hand: `vdh report results --check` fails "
        "when this file differs from a fresh render.",
        "",
        f"{_anchor('ledger.counts')} Ledger: {len(stages)} stage runs, {len(calls)} model calls, "
        f"{len(changes)} routing changes.",
        "",
    ]

    # 1. per stage (per product, then all products)
    L += ["## Cost and time per stage", ""]
    if not stages:
        L += ["No stage runs in the ledger yet.", ""]
    else:
        L += [
            "| product | stage | runs | ok | time (s) | cost | cost basis | tokens in / out / cache r / cache w |",
            "|---|---|---|---|---|---|---|---|",
        ]
        groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for s in stages:
            groups[(s.get("product_id") or "-", s["stage"])].append(s)
            groups[("all products", s["stage"])].append(s)
        for (pid, stage), rs in sorted(groups.items(), key=lambda kv: (kv[0][0] == "all products", kv[0])):
            L.append(_stage_line(pid, stage, rs))
        L.append(_stage_line("all products", "total", stages))
        L.append("")

    # 2. per order (new product and change)
    L += ["## Cost and time per order (new product and each accepted change)", ""]
    by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in stages:
        if s.get("order_id"):
            by_order[s["order_id"]].append(s)
    if not by_order:
        L += ["No stage runs linked to an order yet.", ""]
    else:
        L += [
            "| order | kind | product | version(s) | stage runs | wall time (s) | stage time (s) | cost |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for oid, rs in sorted(by_order.items(), key=lambda kv: min(r["started_at"] for r in kv[1])):
            c = _Costs()
            for r in rs:
                c.add(r.get("cost_usd"), r.get("cost_basis"))
            wall = (max(_ts(r["ended_at"]) for r in rs) - min(_ts(r["started_at"]) for r in rs)).total_seconds()
            busy = sum(r.get("duration_ms") or 0 for r in rs) / 1000
            kinds = sorted({r.get("order_kind") or "-" for r in rs})
            vers = sorted({r.get("product_version") or "-" for r in rs})
            pids = sorted({r.get("product_id") or "-" for r in rs})
            L.append(
                f"| {_anchor('order.' + oid)} `{oid}` | {', '.join(kinds)} | {', '.join(pids)} | "
                f"{', '.join(vers)} | {len(rs)} | {wall:.1f} | {busy:.1f} | {c} |"
            )
        L.append("")

    # 3. per delivery
    L += ["## Cost and latency per delivery", ""]
    files = sorted(deliveries_dir.glob("*.jsonl")) if deliveries_dir.is_dir() else []
    if not files:
        L += ["No `deliveries/*.jsonl` exports yet.", ""]
    else:
        rt_by_req: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in calls:
            if c.get("scope") == "runtime" and c.get("delivery_request_id"):
                rt_by_req[c["delivery_request_id"]].append(c)
        L += [
            "| Sim Hours run | product(s) | deliveries | runtime model calls | runtime cost | cost per delivery "
            "| latency p50 / p95 / max (ms) |",
            "|---|---|---|---|---|---|---|",
        ]
        for f in files:
            rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
            run = f.stem
            cs = [
                c
                for r in rows
                for key in sorted({r["request_id"], r.get("sim_request_id") or r["request_id"]})
                for c in rt_by_req.get(key, [])
            ]
            cost = _Costs()
            for c in cs:
                cost.add(c.get("cost_usd"), c.get("cost_basis"))
            n = len(rows)
            if not cs:
                per, total = "n/a (no runtime model calls in the ledger)", "n/a"
            elif cost.unknown:
                per, total = f"unknown ({cost.unknown} calls with unknown cost)", str(cost)
            else:
                per, total = _usd(cost.known / n if n else None), str(cost)
            lat = [r["latency_ms"] for r in rows if r.get("latency_ms") is not None]
            pids = sorted({r["product_id"] for r in rows})
            L.append(
                f"| {_anchor('delivery.' + run)} `{run}` | {', '.join(pids)} | {n} | {len(cs)} | {total} | "
                f"{per} | {_pct(lat, 0.5)} / {_pct(lat, 0.95)} / {max(lat) if lat else '-'} |"
            )
        L.append("")

    # 4. routing changes
    L += ["## Routing changes", ""]
    if not changes:
        L += ["No routing changes recorded (`ledger/routing_changes.jsonl` is empty).", ""]
    else:
        L += [
            "| change | at | route | before → after | trigger | reason | measured effect | evidence (stage runs) |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for c in sorted(changes, key=lambda c: c["at"]):
            ev = sorted(
                {
                    sid
                    for m in (c.get("evidence_before") or []) + (c.get("evidence_after") or [])
                    for sid in m.get("stage_run_ids", [])
                }
            )
            before, after = _route_str(c.get("before") or {}), _route_str(c.get("after") or {})
            L.append(
                f"| {_anchor('routing.' + c['change_id'])} `{c['change_id']}` | {c['at']} | {c['route']} | "
                f"{_cell(before)} → {_cell(after)} | {c['trigger']} | {_cell(c['reason'])} | "
                f"{_cell(c.get('measured_effect') or 'pending')} | {', '.join(f'`{e}`' for e in ev) or '-'} |"
            )
        L.append("")

    # 5. legend
    L += ["## Cost basis legend", "", "| cost_basis | meaning |", "|---|---|"]
    L += [f"| `{k}` | {v} |" for k, v in COST_BASIS_LEGEND]
    text = "\n".join(L) + "\n"
    if out:
        Path(out).write_text(text, encoding="utf-8")
    return text


def _stage_line(pid: str, stage: str, rs: list[dict[str, Any]]) -> str:
    c = _Costs()
    tok = [0, 0, 0, 0]
    tok_unknown = False
    for r in rs:
        c.add(r.get("cost_usd"), r.get("cost_basis"))
        for i, f in enumerate(("tokens_in", "tokens_out", "tokens_cache_read", "tokens_cache_write")):
            if r.get(f) is None:
                tok_unknown = True
            else:
                tok[i] += r[f]
    ok = sum(1 for r in rs if r.get("outcome") == "ok")
    secs = sum(r.get("duration_ms") or 0 for r in rs) / 1000
    toks = " / ".join(str(t) for t in tok) + (" (some unknown)" if tok_unknown else "")
    return (
        f"| {_anchor(f'stage.{pid}.{stage}')} {pid} | {stage} | {len(rs)} | {ok} | {secs:.1f} | {c} | "
        f"{c.basis()} | {toks} |"
    )


def _route_str(r: dict[str, Any]) -> str:
    parts = [str(r.get(k)) for k in ("harness", "provider", "model") if r.get(k)]
    return "/".join(parts) or json.dumps(r, sort_keys=True)
