import json
import sqlite3
from decimal import Decimal

from harness.ledger.models import ModelCall
from harness.ledger.runtime_import import import_all
from harness.ledger.writer import Ledger, verify_dir


def _product(root, pid, lines, versions):
    d = root / pid
    (d / "logs").mkdir(parents=True)
    (d / "logs" / "llm_calls.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    con = sqlite3.connect(d / "state.db")
    con.execute("create table deliveries (request_id text, kind text, response_json text, version text, at real)")
    con.executemany("insert into deliveries values (?, 'ticket.created', '{}', ?, 0)", versions.items())
    con.commit()
    con.close()


def test_import_runtime_calls(tmp_path):
    products, ledger_dir = tmp_path / "products", tmp_path / "ledger"
    at = "2026-12-19T16:30:00+00:00"
    _product(
        products,
        "acme-abc",
        [
            {
                "at": at,
                "name": "t",
                "model": "openai/gpt-4o-mini",
                "request_id": "acme-abc|T-1",
                "ok": True,
                "tokens_in": 500,
                "tokens_out": 100,
                "cost_usd": 0.0000306,
                "latency_ms": 1800,
            },
            {
                "at": at,
                "name": "t",
                "model": "qwen3.8-flash",
                "request_id": "acme-abc|T-2",
                "ok": True,
                "tokens_in": 1000000,
                "tokens_out": 0,
                "cost_usd": None,
                "latency_ms": 900,
            },
            {
                "at": at,
                "name": "t",
                "model": "openai/gpt-4o-mini",
                "request_id": None,
                "ok": True,
                "tokens_in": 1,
                "tokens_out": 1,
                "cost_usd": 0.0,
                "latency_ms": 1,
            },
        ],
        {"acme-abc|T-1": "1.1.0", "acme-abc|T-2": "1.0.0"},
    )
    (rep,) = import_all(products, ledger_dir)
    assert (rep.seen, rep.added) == (3, 2)  # the call without a delivery is not imported
    rows = {r["delivery_request_id"]: r for r in Ledger(ledger_dir).read(ModelCall)}
    a, b = rows["acme-abc|T-1"], rows["acme-abc|T-2"]
    assert (a["provider"], a["cost_basis"], a["product_version"]) == ("openrouter", "gateway_reported", "1.1.0")
    assert Decimal(a["cost_usd"]) == Decimal("0.000031")
    assert (b["provider"], b["cost_basis"], b["product_version"]) == ("dashscope", "price_table", "1.0.0")
    assert Decimal(b["cost_usd"]) == Decimal("0.15")  # 1M input tokens at the table's $0.15
    (again,) = import_all(products, ledger_dir)
    assert (again.added, again.skipped_existing) == (0, 2)
    assert all(r.ok for r in verify_dir(ledger_dir))
