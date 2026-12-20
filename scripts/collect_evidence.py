"""Copy the run evidence that CLAIMS.md and RELEASES.md cite from the harness's work directory into evidence/.

What it copies (graded runs only, by Sim Hours run id):
  evidence/orders/<order_id>/            events.jsonl, change_plan.json, mold.json, probes.jsonl and the mold
                                         stage's inputs (order, request, view, tools, policy pages, samples)
  evidence/products/<product>/traces/    the live app's per-ticket traces (one JSONL per request id)
  evidence/products/<product>/llm_calls.jsonl   the live app's model calls (also imported into ledger/)
  evidence/products/<product>/state_deliveries.jsonl   the app's state.db `deliveries` table (its answers)
  evidence/products/<product>/mutation/<version>/<gate>.json   every mutant: operator, file, line, diff,
                                         rule tags, killed or survived and by which check
  evidence/products/<product>/gates/     every gate result: per-check trials, failures and observed tool calls
  molds/<product>/<version>/              mold.json and MOLD.md of every released version (the mold the code and
                                         the checks were built from; a change adds a dated rule set)
  evidence/harness_db/*.jsonl            all rows of the harness.db tables orders (without the sealed raw
                                         order), products, versions and routes.
                                         RELEASES.md rows marked "harness.db" come from these

Deliveries are exported separately by `vdh export --sim-run` into deliveries/.
Usage: python scripts/collect_evidence.py [--work ~/.vdh/work]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = [  # the graded Friday (Larkspur) runs
    "01a28c31-a5d1-7660-a453-8b63119490ce",
    "01a28e75-e1ec-7030-8717-c7a5ff697eee",
    "01a28f07-5e74-77a0-923d-5745c5038115",
    "01a28f88-b7e5-7750-8f10-ed442bfc79e4",
    "01a290c5-8152-703a-8d41-971571b0c61a",
]
ORDER_FILES = ["events.jsonl", "change_plan.json", "mold.json", "probes.jsonl"]
INPUT_FILES = [
    "order.json",
    "conversation.jsonl",
    "request.txt",
    "view.json",
    "tools.json",
    "policy_pages.json",
    "samples.jsonl",
]


def copy(src: Path, dst: Path) -> bool:
    if not src.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default=str(Path.home() / ".vdh" / "work"))
    work = Path(ap.parse_args().work).expanduser()
    out = ROOT / "evidence"
    db = sqlite3.connect(f"file:{work / 'harness.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row

    products: set[str] = set()
    for run in RUNS:
        for o in db.execute("SELECT order_id, product_id FROM orders WHERE run_id = ?", (run,)):
            if o["product_id"]:
                products.add(o["product_id"])
            src = work / "orders" / o["order_id"]
            dst = out / "orders" / o["order_id"]
            for f in ORDER_FILES:
                copy(src / f, dst / f)
            for f in INPUT_FILES:
                copy(src / "moldws" / "inputs" / f, dst / "inputs" / f)

    for pid in sorted(products):
        p = out / "products" / pid
        copy(work / "products" / pid / "logs" / "traces", p / "traces")
        copy(work / "products" / pid / "logs" / "llm_calls.jsonl", p / "llm_calls.jsonl")
        copy(work / "examiner" / pid / "gates", p / "gates")
        copy(work / "examiner" / f"{pid}__prechange" / "gates", p / "gates_prechange")
        copy(work / "examiner" / pid / "mutation", p / "mutation")  # ledger mutation_runs.report_path
        state = work / "products" / pid / "state.db"
        if state.exists():  # the app's own record of each answer: request id, kind, response, version, time
            sdb = sqlite3.connect(f"file:{state}?mode=ro", uri=True)
            sdb.row_factory = sqlite3.Row
            rows = [dict(r) for r in sdb.execute("SELECT * FROM deliveries ORDER BY at")]
            (p / "state_deliveries.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
            sdb.close()
        rels = work / "products" / pid / "releases"
        for rel in sorted(rels.iterdir()) if rels.is_dir() else []:
            for f in ("mold.json", "MOLD.md"):
                copy(rel / "mold" / f, ROOT / "molds" / pid / rel.name / f)

    hdb = out / "harness_db"
    hdb.mkdir(parents=True, exist_ok=True)
    cols = (
        "order_id, run_id, kind, product_id, client_name, request_text, virtual_now, received_at, "
        "state, stage, note, release_json, response_json, updated_at"
    )
    tables = {  # every row (RELEASES.md reads all of them); the sealed raw order is left out
        "orders": f"SELECT {cols} FROM orders ORDER BY received_at",  # noqa: S608 (fixed column names)
        "products": "SELECT * FROM products ORDER BY created_at",
        "versions": "SELECT * FROM versions ORDER BY started_at",
        "routes": "SELECT * FROM routes ORDER BY product_id",
    }
    for name, sql in tables.items():
        rows = [dict(r) for r in db.execute(sql)]
        (hdb / f"{name}.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        print(f"{name}: {len(rows)} rows")
    print(f"products: {sorted(products)}")


if __name__ == "__main__":
    main()
