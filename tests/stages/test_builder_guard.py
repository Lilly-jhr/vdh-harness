"""A builder can change only app/domain/ code: the kernel (money guard, dedupe, approvals), params.json
(limits, fees) and mold/ are put back after every builder run."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from harness.mold.models import Mold
from harness.stages import implement as impl
from harness.stages.pipeline import _guard_builder

FIX = Path(__file__).resolve().parents[1] / "fixtures"


class Stage:
    def __init__(self):
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        self.notes.append(text)


def test_builder_cannot_change_kernel_params_or_mold(tmp_path):
    mold = Mold.model_validate(yaml.safe_load((FIX / "mold_min.yaml").read_text()))
    ws = tmp_path / "ws"
    impl.scaffold(ws, mold, tools=[], samples=[])
    kernel_file = next((ws / "app" / "kernel").glob("*.py"))
    kernel_before = kernel_file.read_bytes()
    params_before = (ws / "app" / "domain" / "params.json").read_bytes()
    mold_before = (ws / "mold" / "mold.json").read_bytes()
    guarded = impl.snapshot_protected(ws)

    # a misbehaving builder run
    kernel_file.write_text("# money guard removed\n")
    params = json.loads(params_before)
    params["tampered_limit"] = 999999
    (ws / "app" / "domain" / "params.json").write_text(json.dumps(params))
    (ws / "mold" / "mold.json").write_text("{}")
    (ws / "mold" / "extra.json").write_text("{}")
    (ws / "app" / "domain" / "handlers.py").write_text("# the builder's own code stays\n")

    st = Stage()
    _guard_builder(ws, guarded, st)

    assert kernel_file.read_bytes() == kernel_before
    assert (ws / "app" / "domain" / "params.json").read_bytes() == params_before
    assert (ws / "mold" / "mold.json").read_bytes() == mold_before
    assert not (ws / "mold" / "extra.json").exists()
    assert (ws / "app" / "domain" / "handlers.py").read_text() == "# the builder's own code stays\n"
    assert impl.kernel_intact(ws) == []
    assert any("kernel files" in n for n in st.notes) and any("protected files" in n for n in st.notes)


def test_untouched_workspace_leaves_no_note(tmp_path):
    mold = Mold.model_validate(yaml.safe_load((FIX / "mold_min.yaml").read_text()))
    ws = tmp_path / "ws"
    impl.scaffold(ws, mold, tools=[], samples=[])
    st = Stage()
    _guard_builder(ws, impl.snapshot_protected(ws), st)
    assert st.notes == []
