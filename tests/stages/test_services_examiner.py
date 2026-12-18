"""The pipeline's examine adapter: checks land outside the product, earlier checks retire, changes keep
untouched rules' checks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import yaml

from harness.examiner.examiner import ExaminerModel
from harness.mold.models import Mold
from harness.stages.services import make_examiner


def _mold() -> Mold:
    m = yaml.safe_load((Path(__file__).resolve().parents[1] / "fixtures" / "mold_min.yaml").read_text())
    return Mold.model_validate(m)


class StubModel(ExaminerModel):
    name = "stub-qwen"

    def __init__(self, answers: list[str]):
        self.answers = answers

    def complete(self, prompt: str, *, max_tokens: int = 8000):
        return self.answers.pop(0), {"model": self.name, "tokens_in": 1, "tokens_out": 1, "latency_ms": 1}


def _check(cid: str, rule: str) -> dict:
    return {
        "check_id": cid,
        "covers": [rule],
        "class": "positive",
        "money": True,
        "k": 1,
        "rationale": f"{rule} rule",
        "deliveries": [{"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z", "payload": {"t": 1}}],
        "expect": {"effects": [{"tool": "pay_refund", "count": 1, "args": {"amount": 100}}]},
    }


class Notes:
    id = "sr-test"

    def __init__(self):
        self.notes, self.calls = [], []

    def note(self, t):
        self.notes.append(t)

    def add_call(self, u):
        self.calls.append(u)


def test_examine_adapter_saves_retires_and_keeps(tmp_path, monkeypatch):
    monkeypatch.setenv("VDH_PUBLISH_CHECKS", "0")
    mold = _mold()
    mold_path = tmp_path / "mold.json"
    mold_path.write_text(mold.model_dump_json(), encoding="utf-8")
    out_dir = tmp_path / "work" / "examiner" / mold.product.product_id
    conv = tmp_path / "conversation.jsonl"
    conv.write_text('{"text": "refunds within 30 days"}\n', encoding="utf-8")

    first = json.dumps({"checks": [_check("C-W1-a", "W1"), _check("C-W2-a", "W2")]})
    st = Notes()
    out = asyncio.run(
        make_examiner(model=StubModel([first]))(
            mold_path=mold_path, product_id=mold.product.product_id, out_dir=out_dir, conversation=conv, stage=st
        )
    )
    assert {"C-W1-a", "C-W2-a"} <= set(out["checks"])
    assert (out_dir / "checks" / "C-W1-a.json").is_file() and st.calls

    # a new build retires every earlier check
    second = json.dumps({"checks": [_check("C-W1-b", "W1"), _check("C-W2-b", "W2")]})
    asyncio.run(
        make_examiner(model=StubModel([second]))(
            mold_path=mold_path, product_id=mold.product.product_id, out_dir=out_dir, conversation=None, stage=st
        )
    )
    names = {p.stem for p in (out_dir / "checks").glob("*.json")}
    assert "C-W1-a" not in names and {"C-W1-b", "C-W2-b"} <= names
    assert any((out_dir / "superseded").rglob("C-W1-a.json"))


def test_examiner_model_found_from_settings_when_env_is_empty(monkeypatch):
    """The server does not export .env: the examiner must still find DashScope through Settings."""
    import types

    import harness.config as config
    from harness.stages import services

    for k in ("VDH_EXAMINE_BASE_URL", "VDH_EXAMINE_API_KEY", "VDH_EXAMINE_MODEL", "DASHSCOPE_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    secret = types.SimpleNamespace(get_secret_value=lambda: "k")
    monkeypatch.setattr(
        config,
        "Settings",
        lambda: types.SimpleNamespace(dashscope_base_url="https://ds.example", dashscope_api_key=secret),
    )
    m = services.examiner_model()
    assert m.name == "qwen3.6-plus" and m.base_url == "https://ds.example"
    monkeypatch.setenv("VDH_EXAMINE_MODEL", "qwen-max")
    assert services.examiner_model().name == "qwen-max"
