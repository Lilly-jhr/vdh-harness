"""Rehearse a full kernel build on a past order, offline (no Sim Hours run):

    uv run python scripts/rehearse_build.py --order-dir ~/.vdh/work/orders/<run>__halden-order-1 \\
        --mold <mold.json> --conversation <conversation.jsonl> --pid halden-trail-r1 --examine-model qwen3.6-plus

Reuses a mold already written (skips the mold stage) unless ``--fresh-mold``, which runs the real mold
stage and takes only the order record (request text, ids, times) from ``--mold``.
Then it runs the real pipeline: product repo
``rehearsal-<pid>`` (GitHub App, private) + issue → scaffold → jailed Claude Code builder ∥ non-Claude
examiner → gate (≤3 loops). Stage runs go to the ledger under a ``rehearsal-`` harness run id.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _traces_to_probes(traces: Path, out: Path) -> int:
    per_tool: dict[str, int] = {}
    n = 0
    with open(out, "a", encoding="utf-8") as fh:
        for f in sorted(traces.glob("*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                tool = r.get("tool")
                if r.get("event") != "world_call" or not tool or not (r.get("result") or {}).get("ok"):
                    continue
                if per_tool.get(tool, 0) >= 3:
                    continue
                per_tool[tool] = per_tool.get(tool, 0) + 1
                fh.write(
                    json.dumps(
                        {
                            "tool": tool,
                            "args": r.get("args"),
                            "result": r["result"],
                            "error": None,
                            "source": f"trace {f.name}",
                        }
                    )
                    + "\n"
                )
                n += 1
    return n


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--order-dir", required=True, type=Path)
    ap.add_argument("--mold", required=True, type=Path)
    ap.add_argument("--conversation", required=True, type=Path)
    ap.add_argument("--pid", default="halden-trail-r1")
    ap.add_argument("--examine-model", default="qwen3.6-plus")
    ap.add_argument("--out", type=Path, default=ROOT / ".rehearsal")
    ap.add_argument("--version", default="1.0.0")
    ap.add_argument("--fresh-mold", action="store_true", help="write a new mold; --mold gives only the order record")
    ap.add_argument(
        "--samples-from-traces",
        type=Path,
        help="a product's logs/traces dir: its world calls stand in for practice probes",
    )
    a = ap.parse_args()

    from harness.config import Settings

    s = Settings()
    if s.dashscope_api_key is None or not s.dashscope_base_url:
        print("DashScope is not configured in .env (examiner model)")
        return 2
    os.environ.setdefault("VDH_EXAMINE_BASE_URL", s.dashscope_base_url)
    os.environ.setdefault("VDH_EXAMINE_API_KEY", s.dashscope_api_key.get_secret_value())
    os.environ["VDH_EXAMINE_MODEL"] = a.examine_model

    from harness.mold.models import Mold
    from harness.stages.pipeline import build_new
    from harness.stages.services import default_routing, make_examiner, make_gate, make_services

    od = a.out / "orders" / f"rehearsal__{a.pid}"
    od.mkdir(parents=True, exist_ok=True)
    for name in ("tools.json", "probes.jsonl", "view.json", "policy_pages.json"):
        if (a.order_dir / name).is_file():
            shutil.copy2(a.order_dir / name, od / name)
    if a.samples_from_traces:
        n = _traces_to_probes(a.samples_from_traces, od / "probes.jsonl")
        print(f"{n} world calls from traces added as practice samples")
    mold = json.loads(a.mold.read_text(encoding="utf-8"))
    mold["product"]["product_id"] = a.pid
    mold["product"]["version"] = a.version
    Mold.model_validate(mold)
    order = mold["orders"][0]
    if a.fresh_mold:
        (od / "mold.json").unlink(missing_ok=True)
    else:
        (od / "mold.json").write_text(json.dumps(mold, indent=1), encoding="utf-8")

    from harness.orders.service import _samples_from

    run_id = "rehearsal-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    svc = make_services(
        harness_run_id=run_id, rehearsal=True, routing=default_routing(), examine=make_examiner(), gate=make_gate()
    )

    t0 = time.monotonic()

    async def status(stage: str, note: str) -> None:
        print(f"[{time.monotonic() - t0:6.0f}s] {stage}: {note}", flush=True)

    meta = {
        "order_id": "halden-order-1",
        "kind": "new_product",
        "sim_run_id": "rehearsal",
        "product_id": a.pid,
        "client_name": mold["product"].get("client_name", ""),
        "version": a.version,
        "received_at": order.get("received_at"),
        "virtual_now": order.get("virtual_now"),
        "request_text": order.get("request_text", ""),
    }
    res = await build_new(
        svc,
        order_id=f"rehearsal__{a.pid}",
        sim_run_id="rehearsal",
        product_id=a.pid,
        order_dir=od,
        conversation=a.conversation,
        request_text=order.get("request_text", ""),
        order_meta=meta,
        version=a.version,
        samples=_samples_from(od / "probes.jsonl"),
        on_status=status,
    )
    print(
        json.dumps(
            {
                "ok": res.ok,
                "version": res.version,
                "commit": res.commit_sha,
                "repo": res.repo_url,
                "release_dir": str(res.release_dir),
                "notes": res.notes,
                "gate": {k: v for k, v in (res.gate or {}).items() if k != "feedback"},
                "feedback": (res.gate or {}).get("feedback"),
                "harness_run_id": run_id,
                "minutes": round((time.monotonic() - t0) / 60, 1),
            },
            indent=1,
            default=str,
        ),
        flush=True,
    )
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
