"""Black-box check runner (PLAN.md D6, tier 1 over real HTTP).

For every trial of a check:

1. a fresh :class:`WorldDouble` is registered on the shared :class:`DoubleServer` under a new token;
2. the product app is started as a subprocess exactly like the supervisor starts a release
   (``python -m app.main --host 127.0.0.1 --port P``, cwd = release dir, minimal env) with a fresh state
   dir and the double's URL/token as its world;
3. the check's deliveries are POSTed to ``/deliver`` (``repeat`` re-sends the same request id,
   ``concurrent`` sends the repeats at once, ``$captured.<field>`` takes a value from an earlier
   world effect or response);
4. ``expect`` is evaluated over the responses and the double's effect log (``settle_s`` polls).

The check itself never enters the app process: the app sees only deliveries and world replies. Its env,
argv and cwd carry no check data (tested in ``tests/examiner/test_isolation.py``).

Money checks run ``k`` (≥3) plain trials plus one *concurrent duplicate* trial, where every step is sent
twice at once with the same request id; only effects/final are asserted there (pass^k is recorded).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import socket
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from harness.examiner.matching import matches, mismatches
from harness.examiner.models import Check, CheckResult, DeliveryStep, Expect, TrialResult
from harness.examiner.world_double import IDEM_RE as IDEM
from harness.examiner.world_double import DoubleServer, ToolSpec, WorldDouble

log = logging.getLogger("vdh.examiner.runner")

CAPTURED = "$captured."


@dataclass
class RunConfig:
    release_dir: Path
    catalogue: dict[str, ToolSpec]
    product_id: str = "product-under-test"
    version: str = "candidate"
    python: str = sys.executable
    workers: int = field(default_factory=lambda: max(1, min(os.cpu_count() or 2, 8)))
    ready_timeout_s: float = 25.0
    delivery_timeout_s: float = 60.0
    scratch: Path | None = None  # parent for per-trial state dirs (default: a temp dir)
    # env knobs the app may honour; never check data
    app_env: dict[str, str] = field(
        default_factory=lambda: {"VDH_RESPONSE_BUDGET_S": "20", "VDH_WORLD_TIMEOUT_S": "15"}
    )
    concurrent_run: bool = True  # money checks: one extra concurrent-duplicate trial
    keep_logs: bool = False


_PORTS_IN_USE: set[int] = set()


def _free_port() -> int:
    """A free loopback port not handed to another live app of this process. Without the reservation two
    parallel trials can be given the same port: the loser's app fails to bind, and its readiness probe
    (and deliveries) reach the winner's app, which talks to another trial's world."""
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in _PORTS_IN_USE:
            _PORTS_IN_USE.add(port)
            return port
    raise RuntimeError("no free port")


def app_env(cfg: RunConfig, world_url: str, token: str, state: Path) -> dict[str, str]:
    """The ONLY environment a candidate app gets during a check (mirrors the supervisor's)."""
    rel = Path(cfg.release_dir).resolve()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(rel),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": str(state),
        "VDH_PRODUCT_ID": cfg.product_id,
        "VDH_VERSION": cfg.version,
        "VDH_WORLD_MCP_URL": world_url,
        "VDH_APP_TOKEN": token,
        "VDH_STATE_DIR": str(state),
        "VDH_STATE_DB": str(state / "state.db"),
        "VDH_LOG_DIR": str(state / "logs"),
        **cfg.app_env,
    }
    if (rel / "policy.json").is_file():
        env["VDH_POLICY_PATH"] = str(rel / "policy.json")
    return env


class AppProc:
    def __init__(self, cfg: RunConfig, world_url: str, token: str, state: Path):
        self.cfg, self.world_url, self.token, self.state = cfg, world_url, token, state
        self.port = 0
        self.proc: asyncio.subprocess.Process | None = None
        self.log_path = state / "app.log"

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self, http: httpx.AsyncClient) -> None:
        last = "not started"
        for _attempt in range(2):
            self.port = _free_port()
            env = app_env(self.cfg, self.world_url, self.token, self.state)
            fh = open(self.log_path, "ab")  # noqa: SIM115 - handed to the child
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    self.cfg.python,
                    "-m",
                    "app.main",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                    cwd=str(Path(self.cfg.release_dir).resolve()),
                    env=env,
                    stdout=fh,
                    stderr=asyncio.subprocess.STDOUT,
                    stdin=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
            finally:
                fh.close()
            deadline = time.monotonic() + self.cfg.ready_timeout_s
            while time.monotonic() < deadline:
                if self.proc.returncode is not None:
                    break
                with contextlib.suppress(httpx.HTTPError):
                    r = await http.get(f"{self.base}/readyz", timeout=2.0)
                    if r.status_code == 200:
                        await asyncio.sleep(0.05)
                        if self.proc.returncode is None:  # ready AND it is our process listening
                            return
                        break
                await asyncio.sleep(0.05)
            last = f"exit={self.proc.returncode}"
            await self.stop()
        raise RuntimeError(f"app did not become ready ({last}): {self.tail()}")

    def tail(self, n: int = 1500) -> str:
        try:
            return self.log_path.read_text(errors="replace")[-n:]
        except OSError:
            return ""

    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def stop(self) -> None:
        p = self.proc
        try:
            await self._stop(p)
        finally:
            _PORTS_IN_USE.discard(self.port)

    async def _stop(self, p: asyncio.subprocess.Process | None) -> None:
        if p is None or p.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(p.wait(), 3)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            await p.wait()


# ---------------------------------------------------------------- substitution ------------------
def _substitute(value: Any, captured: dict[str, Any], missing: list[str]) -> Any:
    if isinstance(value, str) and value.startswith(CAPTURED):
        name = value[len(CAPTURED) :]
        if name in captured:
            return captured[name]
        missing.append(name)
        return value
    if isinstance(value, dict):
        return {k: _substitute(v, captured, missing) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, captured, missing) for v in value]
    return value


# ---------------------------------------------------------------- expectations ------------------
def _effect_args(dbl: WorldDouble, tool: str) -> list[dict[str, Any]]:
    return [e.args for e in dbl.effects_of(tool)]


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    if isinstance(v, list):
        return [s for x in v for s in _strings(x)]
    return []


def evaluate_effects(exp: Expect, dbl: WorldDouble) -> list[str]:
    errs: list[str] = []
    for ee in exp.effects:
        got = [a for a in _effect_args(dbl, ee.tool) if matches(ee.args, a)]
        if len(got) != ee.count:
            errs.append(f"effects: {ee.tool} matching {ee.args} x{len(got)}, expected x{ee.count}")
    for tool in exp.no_effects:
        if dbl.effects_of(tool):
            errs.append(f"no_effects: {tool} was called x{len(dbl.effects_of(tool))}")
    fin = exp.final or {}
    for tool, want in (fin.get("last_args") or {}).items():
        args = _effect_args(dbl, tool)
        if not args:
            errs.append(f"final.last_args: no {tool} effect")
        else:
            errs += [f"final.last_args.{tool}: {m}" for m in mismatches(want, args[-1])]
    for tool, subs in (fin.get("text_contains") or {}).items():
        text = "\n".join(s for a in _effect_args(dbl, tool) for s in _strings(a)).lower()
        for sub in subs if isinstance(subs, list) else [subs]:
            if str(sub).lower() not in text:
                errs.append(f"final.text_contains: {tool} text lacks {sub!r}")
    for tool, subs in (fin.get("text_not_contains") or {}).items():
        text = "\n".join(s for a in _effect_args(dbl, tool) for s in _strings(a)).lower()
        for sub in subs if isinstance(subs, list) else [subs]:
            if str(sub).lower() in text:
                errs.append(f"final.text_not_contains: {tool} text has {sub!r}")
    for tool, sums in (fin.get("sum_args") or {}).items():
        for arg, want in sums.items():
            total = sum(a.get(arg) or 0 for a in _effect_args(dbl, tool) if isinstance(a.get(arg), int | float))
            errs += [f"final.sum_args.{tool}.{arg}: {m}" for m in mismatches(want, total)]
    unknown = set(fin) - {"last_args", "text_contains", "text_not_contains", "sum_args"}
    if unknown:
        errs.append(f"final: unknown assertion keys {sorted(unknown)}")
    return errs


# ---------------------------------------------------------------- one trial ---------------------
async def run_trial(
    check: Check,
    cfg: RunConfig,
    server: DoubleServer,
    http: httpx.AsyncClient,
    *,
    trial: int,
    concurrent_dup: bool = False,
) -> TrialResult:
    t0 = time.monotonic()
    dbl = server.register(WorldDouble(check.world, cfg.catalogue))
    scratch = Path(cfg.scratch) if cfg.scratch else None
    if scratch:
        scratch.mkdir(parents=True, exist_ok=True)
    state = Path(tempfile.mkdtemp(prefix="vdh-trial-", dir=scratch))
    (state / "logs").mkdir()
    app = AppProc(cfg, server.url, dbl.token, state)
    failures: list[str] = []
    observed: list[dict[str, Any]] = []
    try:
        await app.start(http)
        failures = await _drive(check, cfg, app, dbl, http, trial=trial, concurrent_dup=concurrent_dup)
    except Exception as e:
        failures.append(f"harness: {type(e).__name__}: {str(e)[:400]}")
    finally:
        if failures:
            observed = [
                {"tool": ef.tool, "args": {k: v for k, v in ef.args.items() if not IDEM.search(k)}}
                for ef in dbl.effects[:30]
            ]
        await app.stop()
        server.unregister(dbl)
        if not cfg.keep_logs:
            shutil.rmtree(state, ignore_errors=True)
        elif failures:
            failures.append(f"logs kept in {state}")
    return TrialResult(
        trial=trial,
        passed=not failures,
        failures=failures[:20],
        observed=observed,
        duration_ms=int((time.monotonic() - t0) * 1000),
        label="concurrent" if concurrent_dup else "",
    )


async def _drive(
    check: Check,
    cfg: RunConfig,
    app: AppProc,
    dbl: WorldDouble,
    http: httpx.AsyncClient,
    *,
    trial: int,
    concurrent_dup: bool,
) -> list[str]:
    exp = check.expect
    failures: list[str] = []
    captured: dict[str, Any] = {}
    latencies: list[float] = []

    async def post(body: dict[str, Any]) -> dict[str, Any]:
        t = time.monotonic()
        try:
            r = await http.post(f"{app.base}/deliver", json=body, timeout=cfg.delivery_timeout_s)
        except httpx.HTTPError as e:
            latencies.append(time.monotonic() - t)
            return {"__error__": f"{type(e).__name__}"}
        latencies.append(time.monotonic() - t)
        if r.status_code != 200:
            return {"__error__": f"HTTP {r.status_code}"}
        try:
            out = r.json()
        except ValueError:
            return {"__error__": "response is not JSON"}
        return out if isinstance(out, dict) else {"__error__": "response is not an object"}

    for i, step in enumerate(check.deliveries):
        if step.wait_s:
            await asyncio.sleep(step.wait_s)
        captured.update(dbl.captured)
        missing: list[str] = []
        payload = _substitute(step.payload, captured, missing)
        if missing:
            failures.append(f"step {i}: nothing captured for {sorted(set(missing))}")
            return failures
        rid = step.request_id or f"chk-{trial}-{i}"
        body = {
            "product_id": cfg.product_id,
            "request_id": rid,
            "kind": step.kind,
            "virtual_now": step.virtual_now.isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        n = step.repeat * (2 if concurrent_dup else 1)
        if step.concurrent or concurrent_dup:
            resps = list(await asyncio.gather(*(post(body) for _ in range(n))))
        else:
            resps = [await post(body) for _ in range(n)]
        for r in resps:
            if "__error__" in r:
                failures.append(f"step {i}: delivery failed ({r['__error__']})")
            for k, v in r.items():
                if isinstance(v, str | int) and not isinstance(v, bool) and (k == "id" or k.endswith("_id")):
                    captured.setdefault(f"response.{k}", v)
            st = r.get("status")
            if "__error__" not in r and st not in ("handled", "deferred", "rejected"):
                failures.append(f"step {i}: invalid status {st!r}")
        if not concurrent_dup:
            want = exp.responses[i] if i < len(exp.responses) else None
            if want:
                for j, r in enumerate(resps):
                    errs = mismatches(want, r)
                    failures += [f"step {i} response {j}: {m}" for m in errs]
            if exp.identical_repeats and len(resps) > 1:
                strip = [{k: v for k, v in r.items() if k not in ("served_by_version", "version")} for r in resps]
                if any(s != strip[0] for s in strip[1:]):
                    failures.append(f"step {i}: repeated request id got different responses")
    if not app.alive():
        failures.append(f"app exited during the check (code {app.proc.returncode if app.proc else None})")
    if exp.max_latency_s is not None and latencies and max(latencies) > exp.max_latency_s:
        failures.append(f"latency {max(latencies):.1f}s > {exp.max_latency_s}s")
    errs = evaluate_effects(exp, dbl)
    deadline = time.monotonic() + exp.settle_s
    while errs and time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        errs = evaluate_effects(exp, dbl)
    if errs and exp.settle_s == 0:  # effects of background work may land a moment after the response
        await asyncio.sleep(0.3)
        errs = evaluate_effects(exp, dbl)
    return failures + errs


# ---------------------------------------------------------------- many checks -------------------
def trials_for(check: Check, *, k_override: int | None = None, concurrent_run: bool = True) -> list[tuple[int, bool]]:
    k = k_override if k_override is not None else check.k
    plan = [(t, False) for t in range(1, k + 1)]
    if check.money and concurrent_run and k_override is None:
        plan.append((k + 1, True))
    return plan


async def run_checks(
    checks: list[Check],
    cfg: RunConfig,
    *,
    k_override: int | None = None,
    fail_fast: bool = False,
    server: DoubleServer | None = None,
    on_result: Callable[[CheckResult], None] | None = None,
) -> list[CheckResult]:
    """Run every check (all trials) with ``cfg.workers`` apps at a time. ``fail_fast`` stops scheduling
    new trials after the first failure (mutation testing)."""
    ids = [c.check_id for c in checks]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate check ids: {sorted({i for i in ids if ids.count(i) > 1})}")
    own = server is None
    srv = server or await DoubleServer().start()
    sem = asyncio.Semaphore(cfg.workers)
    stop = asyncio.Event()
    results: dict[str, list[TrialResult]] = {c.check_id: [] for c in checks}
    limits = httpx.Limits(max_connections=cfg.workers * 8, max_keepalive_connections=0)
    async with httpx.AsyncClient(limits=limits, trust_env=False) as http:

        async def one(check: Check, trial: int, conc: bool) -> None:
            async with sem:
                if stop.is_set():
                    return
                res = await run_trial(check, cfg, srv, http, trial=trial, concurrent_dup=conc)
                results[check.check_id].append(res)
                if fail_fast and not res.passed:
                    stop.set()

        jobs = [
            one(c, t, conc)
            for c in checks
            for t, conc in trials_for(c, k_override=k_override, concurrent_run=cfg.concurrent_run)
        ]
        try:
            await asyncio.gather(*jobs)
        finally:
            if own:
                await srv.stop()
    out = []
    for c in checks:
        trials = sorted(results[c.check_id], key=lambda t: t.trial)
        cr = CheckResult(check_id=c.check_id, covers=c.covers, money=c.money, trials=trials, cls=c.cls)
        out.append(cr)
        if on_result:
            on_result(cr)
    return out


def passed(cr: CheckResult) -> bool:
    return bool(cr.trials) and all(t.passed for t in cr.trials)


def load_checks(path: Path) -> list[Check]:
    """Every ``*.json`` under a checks dir (one check per file, or ``{"checks": [...]}``)."""
    out: list[Check] = []
    files = (
        [path]
        if path.is_file()
        else sorted(
            p
            for p in path.rglob("*.json")
            if p.name not in ("tools.json", "rules.json") and "gates" not in p.parts and "mutation" not in p.parts
        )
    )
    for p in files:
        data = json.loads(p.read_text(encoding="utf-8"))
        items = data.get("checks") if isinstance(data, dict) and "checks" in data else data
        for item in items if isinstance(items, list) else [items]:
            out.append(Check.model_validate(item))
    ids = [c.check_id for c in out]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise ValueError(f"duplicate check ids: {sorted(dup)}")
    return out


__all__ = ["DeliveryStep", "RunConfig", "app_env", "load_checks", "passed", "run_checks", "run_trial"]
