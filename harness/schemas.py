"""Export JSON Schemas from the pydantic models (PLAN.md P0.3).

``schemas/*.schema.json`` is generated, never hand-edited. ``check_drift`` is run in CI, so the
committed schemas always match the code.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

from pydantic import BaseModel

from harness.contract import models as contract
from harness.examiner import models as examiner
from harness.ledger import models as ledger
from harness.mold.models import Mold

REPO_ROOT = Path(__file__).resolve().parent.parent
KERNEL_CONTRACT = REPO_ROOT / "templates/product_kernel/app/kernel/contract.py"


def _kernel_contract() -> ModuleType:
    spec = importlib.util.spec_from_file_location("vdh_kernel_contract", KERNEL_CONTRACT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # pydantic resolves postponed annotations via sys.modules
    spec.loader.exec_module(mod)
    return mod


def registry() -> dict[str, type[BaseModel]]:
    k = _kernel_contract()
    return {
        "mold": Mold,
        "check": examiner.Check,
        "gate_record": examiner.GateRecord,
        "mutant_record": examiner.MutantRecord,
        "ledger.stage_run": ledger.StageRun,
        "ledger.model_call": ledger.ModelCall,
        "ledger.routing_change": ledger.RoutingChange,
        "ledger.gate_summary": ledger.GateSummary,
        "ledger.mutation_summary": ledger.MutationSummary,
        "ledger.budget_event": ledger.BudgetEvent,
        "contract.describe_out": contract.DescribeOut,
        "contract.submit_order_in": contract.SubmitOrderIn,
        "contract.submit_order_out": contract.SubmitOrderOut,
        "contract.order_status_out": contract.OrderStatusOut,
        "contract.deliver_in": contract.DeliverIn,
        "contract.deliver_out": contract.DeliverOut,
        "kernel.delivery": k.Delivery,
        "kernel.decision": k.Decision,
        "kernel.delivery_result": k.DeliveryResult,
    }


def render(name: str, model: type[BaseModel]) -> str:
    schema = model.model_json_schema(by_alias=True, mode="validation")
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": f"vdh:{name}", **schema}
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def export_all(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, model in registry().items():
        p = out_dir / f"{name}.schema.json"
        p.write_text(render(name, model), encoding="utf-8")
        written.append(p)
    return written


def check_drift(out_dir: Path) -> list[str]:
    """Names whose committed schema differs from the generated one (or is missing/extra)."""
    problems = []
    expected = {f"{n}.schema.json": render(n, m) for n, m in registry().items()}
    for fname, text in expected.items():
        p = out_dir / fname
        if not p.exists():
            problems.append(f"missing {fname}")
        elif p.read_text(encoding="utf-8") != text:
            problems.append(f"stale {fname}")
    for p in out_dir.glob("*.schema.json"):
        if p.name not in expected:
            problems.append(f"unexpected {p.name}")
    return problems
