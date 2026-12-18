"""Load templates/kernel_app's ``app`` package for these tests without clashing with halden_desk's ``app``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

KERNEL_DIR = Path(__file__).resolve().parents[2] / "templates" / "kernel_app"


def _swap_in() -> dict[str, Any]:
    saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "app" or k.startswith("app.")}
    sys.path.insert(0, str(KERNEL_DIR))
    return saved


def _swap_out(saved: dict[str, Any]) -> None:
    for k in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        del sys.modules[k]
    sys.path.remove(str(KERNEL_DIR))
    sys.modules.update(saved)


@pytest.fixture
def kapp():
    saved = _swap_in()
    try:
        ns = SimpleNamespace(
            contract=importlib.import_module("app.kernel.contract"),
            engine=importlib.import_module("app.kernel.engine"),
            state=importlib.import_module("app.kernel.state"),
            world=importlib.import_module("app.kernel.world"),
            util=importlib.import_module("app.kernel.util"),
            llm=importlib.import_module("app.kernel.llm"),
            main=importlib.import_module("app.main"),
        )
        yield ns
    finally:
        _swap_out(saved)


class FakeWorld:
    """Tiny generic world: get_case (read), pay / note / ask_approval (mutating, idempotent), faults."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.by_key: dict[tuple[str, str], Any] = {}
        self.fail: dict[str, int] = {}
        self.cases = {"C1": {"id": "C1", "owed_cents": 5000}, "C2": {"id": "C2", "owed_cents": 30000}}
        self.n = 0

    async def list_tools(self) -> list[dict]:
        k = {"idempotency_key": {"type": "string"}}
        return [
            {"name": "get_case", "inputSchema": {"properties": {"case_id": {}}}},
            {"name": "pay", "inputSchema": {"properties": {"case_id": {}, "amount": {}, **k}}},
            {"name": "note", "inputSchema": {"properties": {"case_id": {}, "text": {}, **k}}},
            {"name": "ask_approval", "inputSchema": {"properties": {"amount": {}, "subject": {}, **k}}},
        ]

    async def call(self, tool: str, args: dict | None = None) -> Any:
        args = dict(args or {})
        if self.fail.get(tool, 0) > 0:
            self.fail[tool] -= 1
            from harness.world.client import WorldError

            raise WorldError(tool, "503 service_unavailable", retryable=True)
        self.calls.append((tool, args))
        if tool == "get_case":
            return {"ok": True, "data": {"status": "ok", "response": self.cases[args["case_id"]]}}
        key = args.get("idempotency_key")
        if key and (tool, key) in self.by_key:
            return self.by_key[(tool, key)]
        self.n += 1
        body = {"approval_id": f"ap_{self.n}"} if tool == "ask_approval" else {"ok": True, "id": f"{tool}_{self.n}"}
        res = {"ok": True, "data": {"status": "ok", "response": body}}
        if key:
            self.by_key[(tool, key)] = res
        return res

    def writes(self, tool: str) -> list[dict]:
        return [a for t, a in self.calls if t == tool]
