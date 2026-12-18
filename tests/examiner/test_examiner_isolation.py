"""Holdout isolation (PLAN.md D6.1, D6.5): a check never enters the app process.

A spy app records everything it can see (env, argv, cwd and every file under it, every request body);
the canary, the check id and the expectations must appear nowhere in that. The world double is the only
channel, and it serves fixture data only when the app asks for it.
"""

from __future__ import annotations

import json
from pathlib import Path

from harness.examiner.models import Check
from harness.examiner.runner import RunConfig, app_env, run_checks
from harness.examiner.world_double import catalogue_from

SPY = """
import argparse, json, os, sys
from pathlib import Path
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

OUT = Path(os.environ["VDH_STATE_DIR"]) / "seen.jsonl"

def dump(kind, data):
    with open(OUT, "a") as fh:
        fh.write(json.dumps({"kind": kind, "data": data}) + "\\n")

files = {}
for p in Path.cwd().rglob("*"):
    if p.is_file() and "__pycache__" not in p.parts:
        files[str(p)] = p.read_text(errors="replace")
dump("boot", {"env": dict(os.environ), "argv": sys.argv, "cwd": os.getcwd(), "files": files})

async def deliver(req):
    body = await req.json()
    dump("delivery", body)
    return JSONResponse({"request_id": body.get("request_id"), "status": "handled", "summary": "spy"})

async def ready(_):
    return JSONResponse({"ok": True})

ap = argparse.ArgumentParser(); ap.add_argument("--host"); ap.add_argument("--port", type=int)
a = ap.parse_args()
uvicorn.run(Starlette(routes=[Route("/deliver", deliver, methods=["POST"]), Route("/readyz", ready),
            Route("/healthz", ready)]), host=a.host, port=a.port, log_level="warning")
"""

CHECK = {
    "check_id": "C-SPY-secret-check",
    "canary": "VDH-CANARY-01JSPYSPYSPYSPYSPYSPYSPYSP",
    "covers": ["R1"],
    "class": "positive",
    "money": False,
    "k": 1,
    "rationale": "spy: expectations must stay with the examiner",
    "world": {"fixtures": {"orders_get": [{"match": {"order_id": "O-1"}, "returns": {"secret_fixture": 777}}]}},
    "deliveries": [{"kind": "ticket.created", "virtual_now": "2026-12-14T10:00:00Z", "payload": {"ticket_id": "T1"}}],
    "expect": {"responses": [{"status": "handled"}], "no_effects": ["orders_refund"]},
}


async def test_checks_never_reach_the_app_process(tmp_path):
    rel = tmp_path / "release"
    (rel / "app").mkdir(parents=True)
    (rel / "app" / "__init__.py").write_text("")
    (rel / "app" / "main.py").write_text(SPY)
    checks_dir = tmp_path / "examiner" / "spy" / "checks"
    checks_dir.mkdir(parents=True)
    (checks_dir / "C-SPY.json").write_text(json.dumps(CHECK))
    check = Check.model_validate(CHECK)
    cat = catalogue_from(
        {
            "orders_get": {"type": "object", "properties": {"order_id": {"type": "string"}}},
            "orders_refund": {"type": "object", "properties": {"idempotency_key": {"type": "string"}}},
        }
    )
    cfg = RunConfig(release_dir=rel, catalogue=cat, scratch=tmp_path / "trials", keep_logs=True)
    res = await run_checks([check], cfg)
    assert res[0].trials[0].passed, res[0].trials[0].failures
    seen_files = list((tmp_path / "trials").rglob("seen.jsonl"))
    assert len(seen_files) == 1
    seen = seen_files[0].read_text()
    boot = json.loads(seen.splitlines()[0])["data"]
    for secret in (
        CHECK["canary"],
        CHECK["check_id"],
        "secret_fixture",
        "expectations must stay",
        str(checks_dir),
        "examiner",
        "no_effects",
    ):
        assert secret not in seen, secret
    # the env is exactly the documented contract (nothing inherited from the harness process)
    assert set(boot["env"]) <= set(app_env(cfg, "u", "t", tmp_path)) | {"PWD", "LC_CTYPE", "SHLVL", "_"}
    assert Path(boot["cwd"]).resolve() == rel.resolve()
    assert not any("checks" in str(Path(f).relative_to(rel.resolve())) for f in boot["files"])
    deliveries = [json.loads(x)["data"] for x in seen.splitlines()[1:]]
    assert len(deliveries) == 1 and set(deliveries[0]) == {"product_id", "request_id", "kind", "virtual_now", "payload"}


def test_app_env_has_no_secrets_from_the_harness(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("GH_APP_PRIVATE_KEY", "pem")
    cfg = RunConfig(release_dir=tmp_path, catalogue={})
    env = app_env(cfg, "http://127.0.0.1:1/mcp", "tok", tmp_path)
    assert "sk-should-not-leak" not in json.dumps(env) and "pem" not in env.values()
    assert {"VDH_WORLD_MCP_URL", "VDH_APP_TOKEN", "VDH_STATE_DB", "VDH_PRODUCT_ID", "VDH_VERSION"} <= set(env)
