"""Evidence export: ``deliveries/<sim_run_id>.jsonl`` (+ ``.md``) (PLAN.md D8).

Source of truth is ``$WORKDIR/harness.db`` (table ``deliveries``), opened READ-ONLY. When the relay log
``$WORKDIR/logs/relay_items.jsonl`` exists, each delivery also gets the Sim Hours side of the exchange:
when Sim Hours sent it, its deadline, when we replied, and how many times the relay delivered it.

Ids: the harness stores ``<product_id>|<request_id>`` (calls) and ``<product_id>|wh:<webhook_id>``
(webhooks). The export keeps that ``request_id`` and adds ``sim_request_id`` (the id Sim Hours used).
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

FIELDS = (
    "request_id",
    "sim_request_id",
    "product_id",
    "kind",
    "virtual_now",
    "received_at",
    "answered_at",
    "latency_ms",
    "status",
    "served_by_version",
    "completed_by_version",
    "duplicate",
    "duplicates",
    "attempts",
    "state",
    "summary",
    "relay_sent_at",
    "relay_deadline",
    "relay_replied_at",
    "relay_total_s",
    "relay_reply_status",
    "relay_items",
)


def open_ro(db_path: Path) -> sqlite3.Connection:
    """Read-only connection (``mode=ro``): an exporter can never modify harness state."""
    db = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _default_workdir() -> Path:
    from harness.config import get_settings

    return get_settings().workdir


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def relay_index(relay_log: Path, sim_run_id: str) -> dict[str, list[dict[str, Any]]]:
    """``sim_request_id`` → relay log entries for this run (call ``deliver`` and webhooks), in log order."""
    idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if not relay_log.is_file():
        return idx
    for line in relay_log.read_text(encoding="utf-8").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        it = o.get("item") or {}
        if it.get("run_id") != sim_run_id:
            continue
        if it.get("kind") == "call" and it.get("tool") == "deliver":
            rid = (it.get("args") or {}).get("request_id")
        elif it.get("kind") == "webhook":
            rid = f"wh:{it.get('webhook_id')}" if it.get("webhook_id") else None
        else:
            continue
        if rid:
            idx[rid].append(o)
    return idx


def delivery_rows(sim_run_id: str, *, db_path: Path, relay_log: Path | None = None) -> list[dict[str, Any]]:
    db = open_ro(db_path)
    try:
        rows = db.execute(
            "SELECT * FROM deliveries WHERE sim_run_id = ? ORDER BY received_at, request_id", (sim_run_id,)
        ).fetchall()
    finally:
        db.close()
    relay = relay_index(relay_log, sim_run_id) if relay_log else {}
    out = []
    for r in rows:
        d = dict(r)
        sim_rid = d["request_id"].split("|", 1)[1] if "|" in d["request_id"] else d["request_id"]
        rec: dict[str, Any] = {
            "request_id": d["request_id"],
            "sim_request_id": sim_rid,
            "product_id": d["product_id"],
            "kind": d["kind"],
            "virtual_now": d["virtual_now"],
            "received_at": d["received_at"],
            "answered_at": d["answered_at"],
            "latency_ms": d["latency_ms"],
            "status": d["status"],
            "served_by_version": d["served_by_version"],
            "completed_by_version": d["completed_by_version"],
            "duplicate": bool(d["duplicates"]),
            "duplicates": d["duplicates"],
            "attempts": d["attempts"],
            "state": d["state"],
            "summary": d["summary"],
        }
        items = relay.get(sim_rid, [])
        if items:
            first = items[0]
            rec.update(
                relay_sent_at=first["item"].get("sent_at"),
                relay_deadline=first["item"].get("deadline"),
                relay_replied_at=first.get("at"),
                relay_total_s=first.get("total_s"),
                relay_reply_status=first.get("reply_status"),
                relay_items=len(items),
            )
        else:
            rec.update(
                relay_sent_at=None,
                relay_deadline=None,
                relay_replied_at=None,
                relay_total_s=None,
                relay_reply_status=None,
                relay_items=0,
            )
        out.append({k: rec[k] for k in FIELDS})
    return out


def _pct(vals: list[int], p: float) -> int | None:
    if not vals:
        return None
    v = sorted(vals)
    k = max(0, min(len(v) - 1, round(p * (len(v) - 1))))
    return v[k]


def deliveries_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    lat = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
    relay_late = [r for r in rows if r["relay_reply_status"] == "expired"]
    return {
        "deliveries": len(rows),
        "by_status": dict(sorted(Counter(r["status"] or "none" for r in rows).items())),
        "by_kind": dict(sorted(Counter(r["kind"] or "none" for r in rows).items())),
        "by_served_version": dict(sorted(Counter(r["served_by_version"] or "none" for r in rows).items())),
        "completed_by_other_version": sum(
            1 for r in rows if r["completed_by_version"] and r["completed_by_version"] != r["served_by_version"]
        ),
        "duplicates_seen": sum(r["duplicates"] or 0 for r in rows),
        "unanswered": sum(1 for r in rows if not r["answered_at"]),
        "latency_ms_p50": _pct(lat, 0.5),
        "latency_ms_p95": _pct(lat, 0.95),
        "latency_ms_max": max(lat) if lat else None,
        "relay_matched": sum(1 for r in rows if r["relay_items"]),
        "relay_reply_expired": len(relay_late),
    }


def export_deliveries(
    sim_run_id: str,
    *,
    db_path: Path | None = None,
    out_dir: Path | None = None,
    relay_log: Path | None = None,
) -> Path:
    """Write ``<out_dir>/<sim_run_id>.jsonl`` and ``.md``; return the jsonl path. Deterministic output."""
    wd = None if db_path and relay_log else _default_workdir()
    db_path = Path(db_path or wd / "harness.db")  # type: ignore[operator]
    if relay_log is None:
        relay_log = wd / "logs" / "relay_items.jsonl"  # type: ignore[operator]
    out_dir = Path(out_dir or REPO_ROOT / "deliveries")
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = delivery_rows(sim_run_id, db_path=db_path, relay_log=relay_log)
    if not rows:
        raise LookupError(f"no deliveries for sim run {sim_run_id} in {db_path}")
    jl = out_dir / f"{sim_run_id}.jsonl"
    jl.write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    (out_dir / f"{sim_run_id}.md").write_text(_deliveries_md(sim_run_id, rows), encoding="utf-8")
    return jl


def _deliveries_md(sim_run_id: str, rows: list[dict[str, Any]]) -> str:
    s = deliveries_summary(rows)
    products = sorted({r["product_id"] for r in rows})
    lines = [
        f"# Deliveries — Sim Hours run `{sim_run_id}`",
        "",
        f"Generated by `vdh export --sim-run {sim_run_id}` from `harness.db` (read-only) and the relay log. "
        f"Product(s): {', '.join(f'`{p}`' for p in products)}. Raw rows: `{sim_run_id}.jsonl`.",
        "",
        "| figure | value |",
        "|---|---|",
        f"| deliveries | {s['deliveries']} |",
        f"| by status | {_fmt_counts(s['by_status'])} |",
        f"| by kind | {_fmt_counts(s['by_kind'])} |",
        f"| served by version | {_fmt_counts(s['by_served_version'])} |",
        f"| completed by a later version | {s['completed_by_other_version']} |",
        f"| duplicate re-sends absorbed | {s['duplicates_seen']} |",
        f"| unanswered | {s['unanswered']} |",
        f"| harness latency p50 / p95 / max (ms) | {s['latency_ms_p50']} / {s['latency_ms_p95']} / "
        f"{s['latency_ms_max']} |",
        f"| relay replies matched / expired | {s['relay_matched']} / {s['relay_reply_expired']} |",
        "",
        "| received_at | request | kind | status | served | completed | latency ms | relay total s | summary |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        summ = (r["summary"] or "").replace("|", "\\|").replace("\n", " ")[:90]
        lines.append(
            f"| {r['received_at']} | `{r['sim_request_id']}` | {r['kind']} | {r['status']} | {r['served_by_version']} "
            f"| {r['completed_by_version'] or ''} | {r['latency_ms']} | {_blank(r['relay_total_s'])} "
            f"| {summ} |"
        )
    return "\n".join(lines) + "\n"


def _blank(v: Any) -> str:
    return "" if v is None else str(v)


def _fmt_counts(d: dict[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in d.items())


def sim_runs(db_path: Path) -> list[str]:
    db = open_ro(db_path)
    try:
        return [
            r[0]
            for r in db.execute(
                "SELECT DISTINCT sim_run_id FROM deliveries WHERE sim_run_id IS NOT NULL ORDER BY sim_run_id"
            )
        ]
    finally:
        db.close()
