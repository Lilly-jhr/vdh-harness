"""Copy the live apps' model calls into ``ledger/model_calls.jsonl`` (scope ``runtime``).

A live app logs each reader call to ``<workdir>/products/<pid>/logs/llm_calls.jsonl``, with the delivery's
request id, its tokens and, when the provider reports one, its billed cost. This module turns those lines
into ``ModelCall`` rows so that RESULTS.md can give cost per delivery from the ledger.

* The cost basis is decided by ``cost_basis_for``, as for build calls: a cost the provider returned is
  ``gateway_reported``; otherwise tokens x ``config/prices.yaml`` (``price_table``); otherwise ``unknown``.
* The version is the one that answered the delivery (product ``state.db``, table ``deliveries``).
* Import is idempotent: each row's ``call_id`` is derived from the source line, and ids already in the
  ledger are skipped, so running it twice appends nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from harness.ledger.models import ModelCall
from harness.ledger.writer import Ledger
from harness.routing.prices import load_prices
from harness.routing.providers import CallResult, to_model_call


@dataclass
class ImportReport:
    product_id: str
    seen: int = 0
    added: int = 0
    skipped_existing: int = 0


def provider_for(model: str) -> tuple[str, str]:
    """(provider, base_url_kind) for a runtime model name. OpenRouter names carry a vendor prefix."""
    if "/" in model:
        return "openrouter", "openai_compat"
    if model.lower().startswith("qwen"):
        return "dashscope", "openai_compat"
    return "unknown", "openai_compat"


def _versions(product_dir: Path) -> dict[str, str]:
    db = product_dir / "state.db"
    if not db.exists():
        return {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {rid: ver for rid, ver in con.execute("select request_id, version from deliveries")}
    finally:
        con.close()


def _call_id(pid: str, line: str) -> str:
    return "mc_rt_" + hashlib.sha256(f"{pid}\n{line}".encode()).hexdigest()[:24]


def import_product(product_dir: Path, ledger: Ledger, existing: set[str]) -> ImportReport:
    pid = product_dir.name
    rep = ImportReport(pid)
    src = product_dir / "logs" / "llm_calls.jsonl"
    if not src.exists():
        return rep
    prices = load_prices()
    versions = _versions(product_dir)
    for line in src.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        rep.seen += 1
        cid = _call_id(pid, line)
        if cid in existing:
            rep.skipped_existing += 1
            continue
        req = r.get("request_id")
        if not req:
            continue  # a runtime row must name its delivery; a call outside a delivery is not imported
        provider, kind = provider_for(str(r.get("model") or ""))
        cost = r.get("cost_usd")
        res = CallResult(
            provider=provider,
            model=str(r.get("model") or "unknown"),
            base_url_kind=kind,
            started_at=datetime.fromisoformat(r["at"]),
            latency_ms=int(r.get("latency_ms") or 0),
            ok=bool(r.get("ok")),
            tokens_in=r.get("tokens_in"),
            tokens_out=r.get("tokens_out"),
            reported_cost_usd=Decimal(str(cost)) if cost is not None else None,
            error=r.get("error"),
        )
        row = to_model_call(
            res,
            prices,
            scope="runtime",
            harness="app_reader",
            delivery_request_id=req,
            product_id=pid,
            product_version=versions.get(req),
        )
        row = ModelCall.model_validate({**row.model_dump(), "call_id": cid})
        ledger.append(row)
        existing.add(cid)
        rep.added += 1
    return rep


def import_all(products_root: Path, ledger_root: Path, only: list[str] | None = None) -> list[ImportReport]:
    ledger = Ledger(ledger_root)
    existing = {r.get("call_id") for r in ledger.read(ModelCall)}
    out = []
    for d in sorted(p for p in products_root.iterdir() if p.is_dir()):
        if only and not any(d.name.startswith(o) for o in only):
            continue
        out.append(import_product(d, ledger, existing))
    return out
