"""The service side of a change order with the early switch, against stand-ins for the supervisor, the
router, Sim Hours and the builder/gate (``change_full``); the mold update and release copies are real."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.orders.service import OrderService
from harness.stages import change as change_mod
from harness.stages import pipeline as pl

MOLD = Path(__file__).resolve().parents[1] / "fixtures" / "mold_min.yaml"


class Repo:
    def __init__(self, ws):
        self.workspace, self.url, self.n = ws, "https://github.com/o/p", 0

    async def issue(self, *a, **k):
        return "#1"

    async def commit(self, *a, **k):
        self.n += 1
        return f"sha{self.n}"

    async def push(self):
        pass


def make_service(tmp_path, ws):
    import yaml

    from harness.mold.models import Mold

    mold = Mold.model_validate(yaml.safe_load(MOLD.read_text()))
    (ws / "mold").mkdir(parents=True)
    (ws / "mold" / "mold.json").write_text(mold.model_dump_json(by_alias=True, exclude_none=True))
    (ws / "app" / "domain").mkdir(parents=True)
    old_rel = tmp_path / "rel-1.0.0"
    (old_rel / "app" / "domain").mkdir(parents=True)
    (old_rel / "app" / "domain" / "params.json").write_text(json.dumps({"rule_sets": []}))

    log: list[tuple] = []
    repo = Repo(ws)

    @contextlib.asynccontextmanager
    async def stage(name, **kw):
        yield SimpleNamespace(add_call=lambda *a, **k: None, note=lambda *a: None, set_commit=lambda *a: None, id="sr")

    async def repo_for(pid):
        return repo

    s = object.__new__(OrderService)
    s.services = SimpleNamespace(stage=stage, repo_for=repo_for)
    s.workdir = tmp_path / "work"
    s._order_llm_env, s.llm_env, s._frozen = {}, {}, set()
    port = iter(range(19000, 19100))

    async def start(pid, version, rel, env):
        log.append(("start", version))
        return SimpleNamespace(port=next(port))

    async def switch(pid, version, port):
        log.append(("switch", version))

    async def _set(order_id, state, stage_, note, release=None):
        log.append(("set", state, stage_))

    async def report(order_id, world, pid, version, sha, url, notes):
        log.append(("report", version, sha))

    async def retire(pid, version):
        log.append(("retire", version))

    s.sup = SimpleNamespace(start=start)
    s.router = SimpleNamespace(switch=switch)
    s.hold = SimpleNamespace(release=lambda pid: None)
    s._set, s._report_change, s._retire = _set, report, retire
    s._spawn = lambda coro: coro.close()
    s._app_env = lambda pid, world, rel: {}
    return s, log, old_rel


@pytest.fixture
def plan(monkeypatch):
    async def classify(text, params, **kw):
        return change_mod.ChangePlan(
            changes={}, needs_code=True, new_logic=["spoiled with photo -> card"], summary="s"
        ), {}

    monkeypatch.setattr(change_mod, "classify_change", classify)
    monkeypatch.setattr("harness.mold.params.write_params", lambda mold, path: Path(path).write_text("{}"))


async def _run(s, old_rel):
    row = {
        "request_text": "Spoiled items with a photo are refunded to the card.",
        "virtual_now": "2026-03-10T13:00:00Z",
        "run_id": "run",
    }
    await s._run_change_kernel("run__c1", row, "p1", {"mcp_url": "x"}, SimpleNamespace(version="1.0.0"), old_rel)


async def test_early_switch_reports_once_then_switches_to_the_later_build(tmp_path, monkeypatch, plan):
    s, log, old_rel = make_service(tmp_path, tmp_path / "ws")

    async def fake_full(svc, *, on_ready, later_version, version, **kw):
        assert await on_ready(version, "sha-early", {"passed": True})
        return pl.BuildResult(True, later_version, "sha-later", None, None, {"passed": True}, early=True)

    monkeypatch.setattr(pl, "change_full", fake_full)
    await _run(s, old_rel)
    assert [x for x in log if x[0] in ("switch", "report")] == [
        ("switch", "1.1.0"),
        ("switch", "1.2.0"),
        ("report", "1.2.0", "sha-early"),
        ("switch", "1.2.1"),
    ]
    assert (s.workdir / "products" / "p1" / "releases" / "1.2.1").is_dir()


async def test_early_switch_with_the_same_code_stops_there(tmp_path, monkeypatch, plan):
    s, log, old_rel = make_service(tmp_path, tmp_path / "ws")

    async def fake_full(svc, *, on_ready, later_version, version, **kw):
        await on_ready(version, "sha-early", {"passed": True})
        return pl.BuildResult(True, later_version, "sha-early", None, None, {"passed": True}, early=True)

    monkeypatch.setattr(pl, "change_full", fake_full)
    await _run(s, old_rel)
    assert [x for x in log if x[0] in ("switch", "report")] == [
        ("switch", "1.1.0"),
        ("switch", "1.2.0"),
        ("report", "1.2.0", "sha-early"),
    ]


async def test_a_failed_report_still_counts_as_live(tmp_path, monkeypatch, plan):
    s, log, old_rel = make_service(tmp_path, tmp_path / "ws")

    async def boom(*a, **k):
        raise RuntimeError("HTTP 401")

    s._report_change = boom
    seen = []

    async def fake_full(svc, *, on_ready, later_version, version, **kw):
        seen.append(await on_ready(version, "sha-early", {"passed": True}))
        return pl.BuildResult(True, later_version, "sha-early", None, None, {"passed": True}, early=True)

    monkeypatch.setattr(pl, "change_full", fake_full)
    await _run(s, old_rel)
    assert seen == [True] and ("switch", "1.2.0") in log


async def test_without_early_switch_the_old_path_switches_and_reports(tmp_path, monkeypatch, plan):
    s, log, old_rel = make_service(tmp_path, tmp_path / "ws")

    async def fake_full(svc, *, on_ready, later_version, version, **kw):
        return pl.BuildResult(True, version, "sha-full", None, None, {"passed": True}, early=False)

    monkeypatch.setattr(pl, "change_full", fake_full)
    await _run(s, old_rel)
    assert [x for x in log if x[0] in ("switch", "report")] == [
        ("switch", "1.1.0"),
        ("switch", "1.2.0"),
        ("report", "1.2.0", "sha-full"),
    ]
