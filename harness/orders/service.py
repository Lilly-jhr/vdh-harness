"""Orders: ``submit_order`` / ``order_status`` and the per-order pipeline (interim scope).

Interim pipeline (PLAN.md D5, cut down for Wednesday; disclosed in order notes):
* ``new_product``: analyse the world (``view`` + ``tools/list`` on the factory token, saved to the
  order dir) → stage the release dir from the product template → start version 1.0.0 → route
  traffic to it → ``mark_build_complete`` with the release record → ``live``.
  No discovery questions, no generated code and no holdout gate yet.
* ``change``: hold new customer deliveries for the product → write the next policy rule set from
  the change text → start the next minor version beside the live one → atomic route switch →
  release held deliveries to the new version → ``report_change_live`` → drain and stop the old one.

Orders are idempotent on ``order_id``: a repeat returns the stored first answer. World tokens are
sealed at rest (SecretBox) and only the app token reaches app processes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harness.contract.models import SubmitOrderIn
from harness.deploy.router import Router
from harness.deploy.supervisor import Supervisor
from harness.discovery.interview import DISCOVERY_BUDGET, policy_text_of, run_discovery
from harness.discovery.probes import run_probes
from harness.jsonutil import iso, utcnow
from harness.secrets import SecretBox
from harness.store import Store, dumps
from harness.world.client import WorldClient, WorldError

log = logging.getLogger("vdh.orders")

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = REPO_ROOT / "templates"
DEFAULT_TEMPLATE = "halden_desk"
FALLBACK_TEMPLATE = "echo_app"
HOLD_MAX_S = 600.0
OLD_VERSION_GRACE_S = 120.0


def order_key(run_id: str, order_id: str) -> str:
    return f"{run_id}__{order_id}" if run_id and order_id else order_id


def external_id(key: str) -> str:
    return key.split("__", 1)[1] if "__" in key else key


def world_is_live(mcp_url: str) -> bool:
    """Check contract hands out a synthetic world url; only real (or local test) worlds get calls."""
    return mcp_url.startswith(("https://", "http://127.0.0.1", "http://localhost"))


def product_id_for(client_name: str, run_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", client_name.lower()).strip("-")[:24] or "product"
    tag = base64.b32encode(hashlib.sha256(run_id.encode()).digest()).decode().lower()[:6]
    return f"{slug}-{tag}"


def next_minor(version: str) -> str:
    major, minor, *_ = ([*version.split("."), "0", "0"])[:3]
    return f"{int(major)}.{int(minor) + 1}.0"


def debrief_feedback(client_name: str | None, root: Path | None = None) -> list[Path]:
    """``feedback/<client slug>/*.md``: what earlier runs' debriefs graded wrong (scripts/debrief_feedback.py).
    Off with VDH_DEBRIEF_FEEDBACK=0."""
    if not client_name or os.environ.get("VDH_DEBRIEF_FEEDBACK", "1") == "0":
        return []
    slug = re.sub(r"[^a-z0-9]+", "-", client_name.lower()).strip("-")
    d = (root or REPO_ROOT / "feedback") / slug
    return sorted(d.glob("*.md")) if d.is_dir() else []


def green_seed(ws: Path, cache: Path, product_id: str, depth: int = 15, start: str = "HEAD") -> Path:
    """The newest commit at or before ``start`` (the caller passes the commit the earlier product released for
    its own new-product order: code from before any change order, whose tests assume one rule set) whose own
    tests all pass, exported to ``<cache>/<product>@<sha>/ws``. Client memory never starts a build from a red
    commit (run 3's last change attempt went live after the shift with 4 failing tests) or from change code
    a new order's mold has no rules for. Falls back to the workspace itself."""
    from harness.stages.implement import run_visible_tests

    out = subprocess.run(
        ["git", "-C", str(ws), "rev-list", f"--max-count={depth}", start], capture_output=True, text=True
    )
    for sha in out.stdout.split():
        dest = cache / f"{product_id}@{sha[:10]}" / "ws"
        if not (dest / "app" / "domain" / "handlers.py").is_file():
            shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir(parents=True, exist_ok=True)
            tar = subprocess.run(["git", "-C", str(ws), "archive", sha], capture_output=True, check=False)
            if tar.returncode != 0:
                continue
            subprocess.run(["tar", "-x", "-C", str(dest)], input=tar.stdout, check=False)
        if not (dest / "app" / "domain" / "handlers.py").is_file():
            continue
        if run_visible_tests(dest).get("ok"):
            return dest
    return ws


def next_patch(version: str) -> str:
    major, minor, patch, *_ = ([*version.split("."), "0", "0"])[:3]
    return f"{int(major)}.{int(minor)}.{int(patch) + 1}"


def _git_head() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class ChangeHold:
    """Customer deliveries that arrive during a change-over wait for the new version (PLAN.md D7)."""

    @staticmethod
    def holds(kind: str) -> bool:
        """Every request the new rules may decide differently waits; approval decisions and schedules don't
        (they act on decisions already stored, which both versions share)."""
        k = kind.lower()
        return not (k.startswith("schedule.") or "approval" in k or k.endswith(".settled"))

    def __init__(self) -> None:
        self._active: dict[str, tuple[datetime, float]] = {}

    def start(self, product_id: str, change_virtual_now: datetime) -> None:
        self._active[product_id] = (change_virtual_now, asyncio.get_running_loop().time())

    def release(self, product_id: str) -> None:
        self._active.pop(product_id, None)

    async def __call__(self, product_id: str, d: Any) -> bool:
        h = self._active.get(product_id)
        if h is None or not self.holds(d.kind):
            return False
        vnow, started = h
        if asyncio.get_running_loop().time() - started > HOLD_MAX_S:
            log.warning("change hold on %s exceeded %ss; releasing to the live version", product_id, HOLD_MAX_S)
            self.release(product_id)
            return False
        return d.virtual_now >= vnow


class OrderService:
    def __init__(
        self,
        store: Store,
        box: SecretBox,
        router: Router,
        supervisor: Supervisor,
        workdir: Path,
        *,
        repo_url: str,
        hold: ChangeHold,
        llm_env: dict[str, str] | None = None,
        template: str = DEFAULT_TEMPLATE,
        webhook_base: str | None = None,
        services: Any = None,
        build_mode: str = "template",
    ):
        self.store, self.box, self.router, self.sup = store, box, router, supervisor
        self.workdir, self.repo_url, self.hold = Path(workdir), repo_url, hold
        self.webhook_base = webhook_base
        self.llm_env = llm_env or {}
        self.template = template if (TEMPLATES / template).is_dir() else FALLBACK_TEMPLATE
        self._tasks: set[asyncio.Task[None]] = set()
        self._product_locks: dict[str, asyncio.Lock] = {}
        # build_mode "kernel": mold → builder → examiner → gate (harness.stages.pipeline); "template": interim path
        self.services = services
        self.build_mode = build_mode if services is not None else "template"
        self._order_llm_env: dict[str, dict[str, str]] = {}
        self._frozen: set[str] = set()

    # ------------------------------------------------------------------ tools ------------------
    async def submit(self, args: dict[str, Any], raw_args: dict[str, Any] | None = None) -> dict[str, Any]:
        # Scenarios reuse order ids across runs (e.g. "check-order-1"): idempotency is per (run, order).
        key = order_key(str(args.get("run_id") or ""), str(args.get("order_id") or ""))
        if key:
            prior = await self._order(key)
            if prior is not None:
                return json.loads(prior["response_json"])
        try:
            o = SubmitOrderIn.model_validate(args)
        except ValidationError as e:
            err = e.errors()[0]
            field = ".".join(str(x) for x in err["loc"]) or "order"
            return {"accepted": False, "product_id": None, "message": f"invalid order: {field}: {err['msg']}"}
        o = o.model_copy(update={"order_id": key})

        raw = raw_args or args
        if o.kind == "new_product":
            pid = o.product_id or product_id_for(o.client_name, o.run_id)
            resp = {
                "accepted": True,
                "product_id": pid,
                "message": "accepted; building version 1.0.0 (check order_status)",
            }
        else:
            pid = o.product_id or ""
            if not pid or await self._product(pid) is None:
                resp = {
                    "accepted": False,
                    "product_id": o.product_id,
                    "message": f"change refused: unknown product_id {o.product_id!r}",
                }
                await self._insert_order(o, pid or None, "failed", resp, raw, note=resp["message"])
                return resp
            resp = {
                "accepted": True,
                "product_id": pid,
                "message": "accepted; shipping the change (check order_status)",
            }
            self.hold.start(pid, o.virtual_now)

        inserted = await self._insert_order(o, pid, "queued", resp, raw)
        if not inserted:  # lost a race with a concurrent identical submit
            prior = await self._order(o.order_id)
            return json.loads(prior["response_json"]) if prior else resp
        if o.kind == "new_product":
            await self._ensure_product(pid, o, raw)
            self._spawn(self._run_new(o.order_id))
        else:
            self._spawn(self._run_change(o.order_id))
        return resp

    async def status(self, order_id: str) -> dict[str, Any]:
        row = await self._order_by_external(order_id)
        if row is None:
            return {"state": "failed", "stage": None, "note": f"unknown order_id {order_id!r}", "release": None}
        release = json.loads(row["release_json"]) if row["release_json"] else None
        return {
            "state": row["state"],
            "stage": row["stage"],
            "note": row["note"] or "",
            # contract: release is a version string ("1.0.0"), not an object
            "release": release.get("version") if isinstance(release, dict) else release,
        }

    # ------------------------------------------------------------------ pipelines --------------
    async def _run_new(self, order_id: str) -> None:
        row = await self._order(order_id)
        pid = row["product_id"]
        world = self._world_of(row)
        live_world = world_is_live(world["mcp_url"])
        lock = self._product_locks.setdefault(pid, asyncio.Lock())
        async with lock:
            try:
                policy = None
                if live_world:
                    await self._set(order_id, "discovering", "analyse", "reading the world (view, tools, policy)")
                    analysis = await self._analyse_patiently(order_id, world)
                    await self._set(order_id, "discovering", "probe", "reading the practice services")
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(240):
                            seed = "\n".join(
                                [
                                    row.get("request_text") or "",
                                    json.dumps(analysis.get("view"), default=str)[:200000],
                                    policy_text_of(analysis.get("policy_pages")),
                                ]
                            )
                            await run_probes(
                                world,
                                analysis.get("tools") or [],
                                self.workdir / "orders" / order_id / "probes.jsonl",
                                seed_text=seed,
                                query_text=(row.get("request_text") or "")
                                + "\n"
                                + policy_text_of(analysis.get("policy_pages")),
                            )
                    await self._set(order_id, "discovering", "discover", "asking the client's people")
                    n = await self._discover(order_id, row, pid, world, analysis)
                    await self._set(order_id, "building", "review", f"{n} questions asked; reviewing the policy")
                    policy = await self._review_gate(order_id)
                else:
                    log.info("order %s: synthetic world url; skipping world calls (contract check)", order_id)

                version = "1.0.0"
                if self.build_mode == "kernel" and live_world:
                    await self._run_new_kernel(order_id, row, pid, world, version)
                    return
                await self._set(order_id, "building", "scaffold", f"staging release {version}")
                rel = self._stage_release(pid, version, policy=policy)

                await self._set(order_id, "deploying", "deploy", f"starting {version}")
                proc = await self.sup.start(pid, version, rel, self._app_env(pid, world, rel))
                await self.router.switch(pid, version, proc.port)

                release = self._release(
                    pid,
                    version,
                    f"order {order_id}: returns desk {version} (template {self.template}, "
                    f"policy from discovery + brief); interim build, no holdout gate yet",
                )
                if live_world:
                    await self._set(order_id, "deploying", "mark_build_complete", "reporting the release")
                    await self._world_call(
                        world,
                        "mark_build_complete",
                        {"order_id": external_id(order_id), "release": release},
                        log_to=order_id,
                    )
                await self._set(order_id, "live", "live", f"{version} live on :{proc.port}", release=release)
            except Exception as e:
                log.exception("order %s failed", order_id)
                await self._set(order_id, "failed", None, f"{type(e).__name__}: {e}"[:500])

    async def _run_change(self, order_id: str) -> None:
        row = await self._order(order_id)
        pid = row["product_id"]
        world = self._world_of(row)
        lock = self._product_locks.setdefault(pid, asyncio.Lock())
        async with lock:
            old = self.router.snapshot(pid)
            try:
                if old is None:
                    raise RuntimeError("product has no live version to change")
                old_rel0 = await self._release_dir(pid, old.version)
                if self.build_mode == "kernel" and (old_rel0 / "app" / "domain" / "params.json").is_file():
                    await self._run_change_kernel(order_id, row, pid, world, old, old_rel0)
                    return
                if world_is_live(world["mcp_url"]):
                    await self._set(order_id, "discovering", "change.discover", "clarifying the change")
                    prod = await self._product(pid)
                    view_p = self.workdir / "orders" / (prod or {}).get("created_order_id", "") / "view.json"
                    view = json.loads(view_p.read_text()) if view_p.is_file() else None
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(12):  # shift traffic is held meanwhile; keep it short
                            await run_discovery(
                                world,
                                view,
                                self._conv_path(pid, order_id),
                                max_questions=4,
                                change_text=row["request_text"] or "",
                            )
                await self._set(order_id, "building", "change.mold", "applying the change to the policy")
                old_rel = await self._release_dir(pid, old.version)
                policy = (
                    json.loads((old_rel / "policy.json").read_text()) if (old_rel / "policy.json").exists() else None
                )
                notes: list[str] = []
                if policy is not None:
                    policy, notes = _apply_change(policy, row["request_text"] or "", row["virtual_now"])
                    (self.workdir / "orders" / order_id).mkdir(parents=True, exist_ok=True)
                    (self.workdir / "orders" / order_id / "change_notes.json").write_text(json.dumps(notes, indent=1))

                version = next_minor(old.version)
                rel = self._stage_release(pid, version, policy=policy)
                await self._set(order_id, "deploying", "deploy", f"starting {version} beside {old.version}")
                proc = await self.sup.start(pid, version, rel, self._app_env(pid, world, rel))
                await self.router.switch(pid, version, proc.port)
                self.hold.release(pid)  # held deliveries re-drive to the new version

                release = self._release(pid, version, f"change {order_id}: " + "; ".join(notes)[:900])
                if world_is_live(world["mcp_url"]):
                    await self._set(order_id, "deploying", "report_change_live", f"{version} serving; reporting")
                    args = {"order_id": external_id(order_id), "version": version}
                    if release.get("commit_sha"):
                        args["commit_sha"] = release["commit_sha"]
                    await self._world_call(world, "report_change_live", args, log_to=order_id)
                await self._set(order_id, "live", "live", f"{version} live; {old.version} draining", release=release)
                self._spawn(self._retire(pid, old.version))
            except Exception as e:
                log.exception("change %s failed", order_id)
                self.hold.release(pid)  # never strand held deliveries: they go to the live version
                await self._set(order_id, "failed", None, f"{type(e).__name__}: {e}"[:500])

    async def _retire(self, pid: str, version: str) -> None:
        await self.sup.drain(pid, version)
        await self.router.wait_idle(pid, version, OLD_VERSION_GRACE_S)
        await asyncio.sleep(OLD_VERSION_GRACE_S)
        route = self.router.snapshot(pid)
        if route is not None and route.version != version:
            await self.sup.stop(pid, version)

    async def _analyse_patiently(self, order_id: str, world: dict[str, Any]) -> dict[str, Any]:
        """Read the world, waiting for it when Sim Hours does not answer. Discovery and the mold need the view,
        the tools and the client's people; building blind loses the run, while the build-phase clock is frozen,
        so waiting costs no deliveries. Waits up to VDH_WORLD_WAIT_S (default 90 min), then goes on with what
        it has."""
        budget = float(os.environ.get("VDH_WORLD_WAIT_S") or 5400)
        start, attempt = time.monotonic(), 1
        got = await self._analyse(order_id, world)
        while not (got.get("tools") or got.get("view") or got.get("run_ended")) and time.monotonic() - start < budget:
            pause = min(300.0, 30.0 * 2 ** (attempt - 1))
            attempt += 1
            note = f"Sim Hours world not answering; waiting {pause:.0f}s before read attempt {attempt}"
            log.warning("order %s: %s", order_id, note)
            await self._set(order_id, "discovering", "analyse", note)
            await asyncio.sleep(pause)
            got = await self._analyse(order_id, world, timeout_s=30)
        if not (got.get("tools") or got.get("view")):
            log.error("order %s: world unreadable after %.0fs; building from the request only", order_id, budget)
        return got

    async def _analyse(self, order_id: str, world: dict[str, Any], *, timeout_s: float = 20) -> dict[str, Any]:
        """Save view, tools/list and the policy pages to the order dir; return what was read."""
        out = self.workdir / "orders" / order_id
        out.mkdir(parents=True, exist_ok=True)
        got: dict[str, Any] = {}
        async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=timeout_s) as wc:
            for name, coro in (("tools", wc.list_tools()), ("view", wc.call("view", {}))):
                try:
                    got[name] = await coro
                except WorldError as e:
                    log.warning("analyse %s: %s failed: %s", order_id, name, e)
                    if "HTTP 401" in str(e) or "run_ended" in str(e):  # the run is over: stop calling
                        got["run_ended"] = True
                        break
            names = {t.get("name") for t in got.get("tools") or []}
            if {"policy_list", "policy_read"} <= names:
                pages: list[Any] = []
                with contextlib.suppress(WorldError):
                    listing = _inner(await wc.call("policy_list", {}))
                    items = listing.get("pages", listing) if isinstance(listing, dict) else listing
                    for p in items if isinstance(items, list) else []:
                        pid = p.get("page_id") or p.get("id") if isinstance(p, dict) else p
                        with contextlib.suppress(WorldError):
                            pages.append(_inner(await wc.call("policy_read", {"page_id": pid})))
                got["policy_pages"] = pages
        for name, val in got.items():
            if name == "run_ended":
                continue
            (out / f"{name}.json").write_text(json.dumps(val, indent=1, default=str))
        return got

    async def _discover(
        self, order_id: str, row: dict[str, Any], pid: str, world: dict[str, Any], analysis: dict[str, Any]
    ) -> int:
        """Interview the client's people. A model (the order's gateway, else the harness's DashScope Qwen;
        VDH_INTERVIEW_MODEL picks the DashScope model, "static" turns the model off) plans each person's
        questions from this order and writes follow-ups; its calls go to the ledger as stage "discover"."""
        from harness.discovery.interviewer import InterviewModel

        env: dict[str, str] = {}
        with contextlib.suppress(Exception):
            raw = json.loads(self.box.open(row["raw_sealed"]))
            env = await gateway_llm_env(raw.get("model_gateway"))
        env = env or self.llm_env
        choice = os.environ.get("VDH_INTERVIEW_MODEL", "qwen3.6-plus")
        model = None if choice == "static" else InterviewModel.from_llm_env(env, choice)
        kwargs = {
            "max_questions": DISCOVERY_BUDGET,
            "policy_text": policy_text_of(analysis.get("policy_pages")),
            "model": model,
            "request_text": row.get("request_text") or "",
            "tools": analysis.get("tools") or [],
        }
        if row.get("kind") == "new_product" and os.environ.get("VDH_REASK_EARLIER", "1") != "0":
            seed = await self._client_memory(row.get("client_name") or "", pid)
            kwargs["prior_conversations"] = await self._prior_conversations(row.get("client_name") or "", pid, seed)
        conv, view = self._conv_path(pid, order_id), analysis.get("view")
        if self.services is None or model is None:
            return await run_discovery(world, view, conv, **kwargs)
        provider = "sim_gateway" if model.source == "gateway" else "dashscope"
        async with self.services.stage(
            "discover",
            order_id=order_id,
            sim_run_id=row["run_id"],
            product_id=pid,
            product_version="1.0.0",
            model=None,
        ) as st:
            n = await run_discovery(world, view, conv, **kwargs, on_call=lambda u: st.add_call(u, provider=provider))
            st.note(f"{n} answers; questions planned by {model.name} ({model.source or 'env'})")
            return n

    async def _review_gate(self, order_id: str) -> dict[str, Any] | None:
        """Optional human review between discovery and build (VDH_REVIEW_GATE=1).

        The virtual clock is frozen in phase 1, so the order waits in ``building/review`` until an
        operator creates ``orders/<id>/APPROVE``. A ``orders/<id>/policy.json`` written during review
        replaces the template policy for this product.
        """
        d = self.workdir / "orders" / order_id
        if os.environ.get("VDH_REVIEW_GATE") == "1":
            log.warning("order %s waiting for review: touch %s", order_id, d / "APPROVE")
            while not (d / "APPROVE").exists():
                await asyncio.sleep(2)
        p = d / "policy.json"
        return json.loads(p.read_text()) if p.exists() else None

    def _conv_path(self, pid: str, order_id: str) -> Path:
        return self.workdir / "conversations" / pid / f"{order_id}.jsonl"

    async def _world_call(self, world: dict[str, Any], tool: str, args: dict[str, Any], *, log_to: str) -> Any:
        """Report to the factory (mark_build_complete, report_change_live). The app is already serving when
        this runs, so a slow or briefly failing Sim Hours must not fail the order: retryable errors (timeouts,
        5xx, network) are retried on a fresh session for up to VDH_WORLD_REPORT_MAX_S (default 45 min). A
        report re-sent after a lost answer may be refused as already done; that counts as done."""
        budget = float(os.environ.get("VDH_WORLD_REPORT_MAX_S") or 2700)
        start, attempt = time.monotonic(), 0
        while True:
            attempt += 1
            try:
                async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=30, max_attempts=4) as wc:
                    log.info("factory %s(%s) attempt %d", tool, sorted(args), attempt)
                    res = await wc.call(tool, args)
            except WorldError as e:
                if attempt > 1 and "already" in e.message.lower():
                    log.info("factory %s: already done (%s)", tool, e.message[:200])
                    self._event(log_to, {"world_call": tool, "args": args, "result": "already done"})
                    return {"ok": True, "already": True}
                waited = time.monotonic() - start
                if not e.retryable or waited >= budget:
                    raise
                pause = min(120.0, 15.0 * 2 ** (attempt - 1))
                log.warning("factory %s attempt %d failed (%s); retry in %.0fs", tool, attempt, e.message[:200], pause)
                self._event(log_to, {"world_call": tool, "attempt": attempt, "error": e.message[:300]})
                await asyncio.sleep(pause)
                continue
            self._event(log_to, {"world_call": tool, "args": args, "result": res})
            if isinstance(res, dict) and res.get("ok") is False:  # the world's refusal envelope
                err = json.dumps(res.get("error") or res, default=str)
                if attempt > 1 and "already" in err.lower():
                    return {"ok": True, "already": True}
                raise WorldError(tool, err[:500])
            return res

    # ------------------------------------------------------------------ helpers ----------------
    def _stage_release(self, pid: str, version: str, policy: dict[str, Any] | None) -> Path:
        rel = self.workdir / "products" / pid / "releases" / version
        if rel.exists():
            shutil.rmtree(rel)
        shutil.copytree(TEMPLATES / self.template, rel, ignore=shutil.ignore_patterns("__pycache__", "tests"))
        if policy is not None:
            (rel / "policy.json").write_text(json.dumps(policy, indent=1))
        return rel

    async def _client_memory(self, client_name: str, pid: str) -> Path | None:
        """The workspace of this client's most recent product that went live (VDH_CLIENT_MEMORY=0 turns it off)."""
        if os.environ.get("VDH_CLIENT_MEMORY", "1") == "0" or not client_name:
            return None
        rows = await self.store.call(
            lambda db: [
                dict(r)
                for r in db.execute(
                    "SELECT p.product_id, o.release_json FROM products p JOIN orders o ON o.product_id = p.product_id "
                    "WHERE p.client_name=? AND p.product_id<>? AND o.state='live' AND o.kind='new_product' "
                    "ORDER BY o.received_at DESC",
                    (client_name, pid),
                )
            ]
        )
        for r in rows:
            ws = self.workdir / "products" / r["product_id"] / "ws"
            if (ws / "app" / "domain" / "handlers.py").is_file():
                try:
                    start = json.loads(r.get("release_json") or "{}").get("commit_sha") or "HEAD"
                except ValueError:
                    start = "HEAD"
                seed = await asyncio.to_thread(green_seed, ws, self.workdir / "seeds", r["product_id"], start=start)
                log.warning("client memory: %s seeds from %s", pid, seed.parent.name)
                return seed
        return None

    async def _prior_conversations(self, client_name: str, pid: str, seed: Path | None) -> list[Path]:
        """Every logged interview with this client for its earlier products (only when client memory is on)."""
        if seed is None or not client_name:
            return []
        rows = await self.store.call(
            lambda db: [
                r[0]
                for r in db.execute(
                    "SELECT product_id FROM products WHERE client_name=? AND product_id<>? ORDER BY created_at",
                    (client_name, pid),
                )
            ]
        )
        out: list[Path] = []
        for other in rows:
            d = self.workdir / "conversations" / other
            out += sorted(p for p in d.glob("*.jsonl") if d.is_dir())
        return out

    def _app_env(self, pid: str, world: dict[str, Any], rel: Path) -> dict[str, str]:
        pdir = self.workdir / "products" / pid
        (pdir / "logs").mkdir(parents=True, exist_ok=True)
        return {
            "VDH_WORLD_MCP_URL": world["mcp_url"],
            "VDH_APP_TOKEN": world["app_token"],
            "VDH_STATE_DB": str(pdir / "state.db"),
            "VDH_POLICY_PATH": str(rel / "app" / "domain" / "params.json")
            if (rel / "app" / "domain").is_dir()
            else str(rel / "policy.json"),
            "VDH_LOG_DIR": str(pdir / "logs"),
            "VDH_PRODUCT_ID": pid,
            **(self._order_llm_env.get(pid) or self.llm_env),
            **({"VDH_MONEY_FREEZE": "1"} if pid in self._frozen else {}),
        }

    def _release(
        self, pid: str, version: str, notes: str, *, repo_url: str | None = None, commit: str | None = None
    ) -> dict[str, Any]:
        rel: dict[str, Any] = {"product_id": pid, "version": version, "notes": notes[:1800]}
        url = repo_url or self.repo_url
        if url and url.startswith("https://") and "<" not in url:
            rel["repo_url"] = url
        if commit or (repo_url is None and (commit := _git_head())):
            rel["commit_sha"] = commit
        if self.webhook_base:  # HTTPS transport only; over relay webhooks arrive as relay items
            rel["webhook_url"] = f"{self.webhook_base.rstrip('/')}/hooks/{pid}"
        return rel

    async def _release_dir(self, pid: str, version: str) -> Path:
        row = await self.store.call(
            lambda db: Store.row(
                db.execute(
                    "SELECT release_dir FROM versions WHERE product_id=? AND version=?", (pid, version)
                ).fetchone()
            )
        )
        return Path(row["release_dir"]) if row else self.workdir / "products" / pid / "releases" / version

    def _world_of(self, row: dict[str, Any]) -> dict[str, Any]:
        raw = json.loads(self.box.open(row["raw_sealed"]))
        w = raw.get("world") or {}
        return {
            "mcp_url": w["mcp_url"],
            "factory_token": w["factory_token"],
            "app_token": w["app_token"],
            "webhook_secret": w.get("webhook_secret"),
        }

    async def webhook_secret_for(self, pid: str) -> str | None:
        row = await self.store.call(
            lambda db: Store.row(
                db.execute(
                    "SELECT * FROM orders WHERE product_id=? AND kind='new_product' ORDER BY received_at DESC LIMIT 1",
                    (pid,),
                ).fetchone()
            )
        )
        return self._world_of(row).get("webhook_secret") if row else None

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _order_by_external(self, ext: str) -> dict[str, Any] | None:
        """order_status carries only Sim Hours' order id: take the newest run's order with that id."""
        return await self.store.call(
            lambda db: Store.row(
                db.execute(
                    "SELECT * FROM orders WHERE order_id=? OR (length(order_id) > length(?) + 2 AND "
                    "substr(order_id, length(order_id) - length(?) - 1) = '__' || ?) ORDER BY received_at DESC LIMIT 1",
                    (ext, ext, ext, ext),
                ).fetchone()
            )
        )

    async def _order(self, order_id: str) -> dict[str, Any] | None:
        return await self.store.call(
            lambda db: Store.row(db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone())
        )

    async def _product(self, pid: str) -> dict[str, Any] | None:
        return await self.store.call(
            lambda db: Store.row(db.execute("SELECT * FROM products WHERE product_id=?", (pid,)).fetchone())
        )

    async def _insert_order(
        self, o: SubmitOrderIn, pid: str | None, state: str, resp: dict[str, Any], raw: dict[str, Any], note: str = ""
    ) -> bool:
        sealed = self.box.seal(json.dumps(raw, default=str))
        now = iso(utcnow())

        def _w(db):
            cur = db.execute(
                "INSERT OR IGNORE INTO orders(order_id, run_id, kind, product_id, client_name, request_text, "
                "virtual_now, received_at, state, stage, note, response_json, raw_sealed, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    o.order_id,
                    o.run_id,
                    o.kind,
                    pid,
                    o.client_name,
                    o.request_text,
                    iso(o.virtual_now),
                    now,
                    state,
                    None,
                    note,
                    dumps(resp),
                    sealed,
                    now,
                ),
            )
            return cur.rowcount == 1

        return await self.store.call(_w)

    async def _ensure_product(self, pid: str, o: SubmitOrderIn, raw: dict[str, Any]) -> None:
        deadline = _deadline_from(raw)

        def _w(db):
            db.execute(
                "INSERT OR IGNORE INTO products(product_id, client_name, sim_run_id, created_order_id, deadline_s, "
                "created_at) VALUES(?,?,?,?,?,?)",
                (pid, o.client_name, o.run_id, o.order_id, deadline, iso(utcnow())),
            )

        await self.store.call(_w)

    async def _set(
        self, order_id: str, state: str, stage: str | None, note: str, release: dict[str, Any] | None = None
    ) -> None:
        def _w(db):
            db.execute(
                "UPDATE orders SET state=?, stage=?, note=?, release_json=COALESCE(?, release_json), updated_at=? "
                "WHERE order_id=?",
                (state, stage, note, dumps(release) if release else None, iso(utcnow()), order_id),
            )

        await self.store.call(_w)
        self._event(order_id, {"state": state, "stage": stage, "note": note})

    def _event(self, order_id: str, rec: dict[str, Any]) -> None:
        d = self.workdir / "orders" / order_id
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": iso(utcnow()), **rec}) + "\n")

    # ------------------------------------------------------------------ kernel build path ------
    async def _run_new_kernel(
        self, order_id: str, row: dict[str, Any], pid: str, world: dict[str, Any], version: str
    ) -> None:
        """mold → product repo → builder ∥ examiner → gate (≤3 loops) → deploy the gated commit."""
        from harness.stages.pipeline import build_new, release_copy

        raw = json.loads(self.box.open(row["raw_sealed"]))
        self._order_llm_env[pid] = await gateway_llm_env(raw.get("model_gateway"))
        order_dir = self.workdir / "orders" / order_id
        samples = _samples_from(order_dir / "probes.jsonl")
        meta = {
            "order_id": external_id(order_id),
            "kind": "new_product",
            "sim_run_id": row["run_id"],
            "product_id": pid,
            "client_name": row["client_name"],
            "version": version,
            "received_at": row["received_at"],
            "virtual_now": row["virtual_now"],
            "request_text": row["request_text"],
        }

        async def on_status(stage: str, note: str) -> None:
            state = {"mold": "building", "scaffold": "building", "implement": "building", "gate": "testing"}
            await self._set(order_id, state.get(stage, "building"), stage, note)

        seed = await self._client_memory(row["client_name"], pid)
        res = await build_new(
            self.services,
            order_id=order_id,
            sim_run_id=row["run_id"],
            product_id=pid,
            order_dir=order_dir,
            conversation=self._conv_path(pid, order_id),
            request_text=row["request_text"] or "",
            order_meta=meta,
            version=version,
            samples=samples,
            on_status=on_status,
            seed=seed,
            prior_conversations=await self._prior_conversations(row["client_name"], pid, seed),
            feedback=debrief_feedback(row["client_name"]),
        )
        if res.release_dir is None:
            raise RuntimeError("; ".join(res.notes) or "build failed before any code was written")
        if _unsafe(res.gate):
            self._frozen.add(pid)  # ship, but no money moves: the gate saw a double effect or lost work
        rel = release_copy(res.release_dir, self.workdir / "products" / pid / "releases" / version)
        await self._set(order_id, "deploying", "deploy", f"starting {version}")
        proc = await self.sup.start(pid, version, rel, self._app_env(pid, world, rel))
        await self.router.switch(pid, version, proc.port)
        gate_note = _gate_line(res.gate)
        release = self._release(
            pid,
            version,
            f"order {external_id(order_id)}: {version} built by the harness from the mold; {gate_note}",
            repo_url=res.repo_url,
            commit=res.commit_sha,
        )
        await self._set(order_id, "deploying", "mark_build_complete", "reporting the release")
        await self._world_call(
            world, "mark_build_complete", {"order_id": external_id(order_id), "release": release}, log_to=order_id
        )
        await self._set(order_id, "live", "live", f"{version} live on :{proc.port}; {gate_note}", release=release)

    async def _run_change_kernel(
        self, order_id: str, row: dict[str, Any], pid: str, world: dict[str, Any], old: Any, old_rel: Path
    ) -> None:
        """Fast path: numbers the domain already reads move by a new dated rule set (live in seconds).
        Full path, when the change needs code: builder + gate on the updated mold, then a second release."""
        from harness.stages.change import classify_change
        from harness.stages.pipeline import change_full, release_copy, update_mold_for_change

        svc = self.services
        text, eff = row["request_text"] or "", row["virtual_now"]
        params = json.loads((old_rel / "app" / "domain" / "params.json").read_text())
        env = self._order_llm_env.get(pid) or self.llm_env
        await self._set(order_id, "building", "change.classify", "mapping the change onto the rules")
        async with svc.stage(
            "change.classify",
            order_id=order_id,
            sim_run_id=row["run_id"],
            product_id=pid,
            product_version=old.version,
            model=env.get("VDH_LLM_MODEL"),
        ) as st:
            plan, usage = await classify_change(
                text,
                params,
                base_url=env.get("VDH_LLM_BASE_URL", ""),
                api_key=env.get("VDH_LLM_API_KEY", ""),
                model=env.get("VDH_LLM_MODEL", ""),
            )
            st.add_call(usage)
            st.note(f"changes {plan.changes}; needs_code={plan.needs_code}; {plan.new_logic or plan.rejected}")
        notes_p = self.workdir / "orders" / order_id
        notes_p.mkdir(parents=True, exist_ok=True)
        (notes_p / "change_plan.json").write_text(
            json.dumps(
                {
                    "changes": plan.changes,
                    "needs_code": plan.needs_code,
                    "new_logic": plan.new_logic,
                    "summary": plan.summary,
                    "rejected": plan.rejected,
                },
                indent=1,
            )
        )
        repo = await svc.repo_for(pid)
        version = next_minor(old.version)
        mold = update_mold_for_change(
            repo.workspace,
            order_id=external_id(order_id),
            sim_run_id=row["run_id"],
            text=text,
            effective_from=eff,
            changes=plan.changes,
            version=version,
            new_logic=plan.new_logic if plan.needs_code else [],
        )
        # ---- fast path: the new rule set's numbers, live now --------------------------------------
        async with svc.stage(
            "change.fast",
            order_id=order_id,
            sim_run_id=row["run_id"],
            product_id=pid,
            product_version=version,
            model=None,
        ) as st:
            issue = await repo.issue(
                f"Change {external_id(order_id)}: {plan.summary or text[:80]}",
                f"Change order text:\n\n> {text}\n\nParams: {plan.changes}\nNeeds code: {plan.new_logic or 'no'}",
                ["change"],
            )
            from harness.mold.params import write_params

            write_params(mold, repo.workspace / "app" / "domain" / "params.json")
            from harness.stages.implement import _changelog_md, render_mold_md

            (repo.workspace / "mold" / "mold.json").write_text(
                mold.model_dump_json(indent=1, by_alias=True, exclude_none=True) + "\n"
            )
            (repo.workspace / "mold" / "MOLD.md").write_text(render_mold_md(mold) + _changelog_md(mold))
            sha = await repo.commit(
                f"Change {version}: new rule set from {eff} ({plan.summary})"[:200], issue_ref=issue, stage_run_id=st.id
            )
            st.set_commit(sha, issue)
        rel = release_copy(repo.workspace, self.workdir / "products" / pid / "releases" / version)
        await self._set(order_id, "deploying", "deploy", f"starting {version} beside {old.version}")
        proc = await self.sup.start(pid, version, rel, self._app_env(pid, world, rel))
        await self.router.switch(pid, version, proc.port)
        self.hold.release(pid)
        self._spawn(self._retire(pid, old.version))
        self._spawn(repo.push())  # after the switch: held deliveries must not wait on GitHub
        if not plan.needs_code:
            await self._report_change(
                order_id,
                world,
                pid,
                version,
                sha,
                repo.url,
                f"change {external_id(order_id)}: {plan.summary}; params {plan.changes}",
            )
            return
        # ---- full path: the parts the params cannot express ----------------------------------------
        await self._set(
            order_id,
            "building",
            "implement.change",
            f"{version} live with the new numbers; building code for: {plan.new_logic}"[:300],
        )
        full_version = next_minor(version)
        later_version = next_patch(full_version)
        live: dict[str, Any] = {}

        async def go_live(v: str, sha: str | None, gate: dict[str, Any]) -> bool:
            """The first code build passed the pre-switch gate: live now, and the change reported live."""
            try:
                rel_e = release_copy(repo.workspace, self.workdir / "products" / pid / "releases" / v)
                proc_e = await self.sup.start(pid, v, rel_e, self._app_env(pid, world, rel_e))
                await self.router.switch(pid, v, proc_e.port)
            except Exception as e:
                log.warning("change %s: early switch to %s failed: %s", order_id, v, e)
                return False
            self._spawn(self._retire(pid, version))
            live.update(version=v, sha=sha)
            try:  # live either way: a failed report must not send the change down the slow path again
                await self._report_change(
                    order_id,
                    world,
                    pid,
                    v,
                    sha,
                    repo.url,
                    f"change {external_id(order_id)}: {plan.summary}; pre-switch {_gate_line(gate)}",
                )
            except Exception as e:
                log.warning("change %s: report_change_live for %s failed: %s", order_id, v, e)
            return True

        res = await change_full(
            svc,
            order_id=order_id,
            sim_run_id=row["run_id"],
            product_id=pid,
            mold=mold,
            repo=repo,
            issue=issue,
            version=full_version,
            on_ready=go_live,
            later_version=later_version,
        )
        if _unsafe(res.gate):
            self._frozen.add(pid)
        if res.early:
            if res.commit_sha == live.get("sha") or _unsafe(res.gate):
                return  # the live code is the code the full gate saw (or the later build is not safe)
            rel3 = release_copy(repo.workspace, self.workdir / "products" / pid / "releases" / later_version)
            proc3 = await self.sup.start(pid, later_version, rel3, self._app_env(pid, world, rel3))
            await self.router.switch(pid, later_version, proc3.port)
            self._spawn(self._retire(pid, full_version))
            await self._set(
                order_id, "live", "live", f"{later_version} live after the full gate: {_gate_line(res.gate)}"
            )
            return
        rel2 = release_copy(repo.workspace, self.workdir / "products" / pid / "releases" / full_version)
        proc2 = await self.sup.start(pid, full_version, rel2, self._app_env(pid, world, rel2))
        await self.router.switch(pid, full_version, proc2.port)
        self._spawn(self._retire(pid, version))
        await self._report_change(
            order_id,
            world,
            pid,
            full_version,
            res.commit_sha,
            repo.url,
            f"change {external_id(order_id)}: {plan.summary}; {_gate_line(res.gate)}",
        )

    async def _report_change(
        self,
        order_id: str,
        world: dict[str, Any],
        pid: str,
        version: str,
        sha: str | None,
        repo_url: str | None,
        notes: str,
    ) -> None:
        release = self._release(pid, version, notes, repo_url=repo_url, commit=sha)
        if world_is_live(world["mcp_url"]):
            await self._set(order_id, "deploying", "report_change_live", f"{version} serving; reporting")
            args = {"order_id": external_id(order_id), "version": version}
            if release.get("commit_sha"):
                args["commit_sha"] = release["commit_sha"]
            await self._world_call(world, "report_change_live", args, log_to=order_id)
        await self._set(order_id, "live", "live", f"{version} live", release=release)

    # ------------------------------------------------------------------ restart ----------------
    async def operator_release(self, pid: str, note: str, report_order_id: str | None = None) -> dict[str, Any]:
        """Ship an operator's hand fix, already written in the product workspace, as the next patch version.

        Same path as a change release: commit (ledger stage "doctor", the commit message says it is an operator
        fix), start the new version beside the live one, switch the route atomically, retire the old version and
        push. With ``report_order_id`` the release is reported to Sim Hours as that change order's release."""
        from harness.stages.pipeline import release_copy

        lock = self._product_locks.setdefault(pid, asyncio.Lock())
        async with lock:
            old = self.router.snapshot(pid)
            if old is None:
                raise RuntimeError(f"{pid} has no live version")
            order = await self.store.call(
                lambda db: Store.row(
                    db.execute(
                        "SELECT * FROM orders WHERE product_id=? AND state='live' ORDER BY received_at DESC LIMIT 1",
                        (pid,),
                    ).fetchone()
                )
            )
            if order is None:
                raise RuntimeError(f"{pid} has no live order")
            world = self._world_of(order)
            major, minor, patch = ([*old.version.split("."), "0", "0"])[:3]
            version = f"{int(major)}.{int(minor)}.{int(patch) + 1}"
            repo = await self.services.repo_for(pid)
            async with self.services.stage(
                "doctor",
                order_id=order["order_id"],
                sim_run_id=order["run_id"],
                product_id=pid,
                product_version=version,
                model=None,
            ) as st:
                issue = await repo.issue(
                    f"Operator hotfix {version}: {note}"[:200],
                    f"A hand fix by the operator, not built by the factory.\n\n{note}\n\n"
                    f"Shipped as {version} beside {old.version} through the harness release path.",
                    ["operator"],
                )
                sha = await repo.commit(
                    f"Operator hotfix {version} (by hand, not by the factory): {note}"[:200],
                    issue_ref=issue,
                    stage_run_id=st.id,
                )
                st.set_commit(sha, issue)
                st.note(f"operator hand fix {old.version} -> {version}: {note}"[:300])
            rel = release_copy(repo.workspace, self.workdir / "products" / pid / "releases" / version)
            proc = await self.sup.start(pid, version, rel, self._app_env(pid, world, rel))
            await self.router.switch(pid, version, proc.port)
            self._spawn(self._retire(pid, old.version))
            self._spawn(repo.push())
            log.warning("operator hotfix %s %s -> %s live on :%d (%s)", pid, old.version, version, proc.port, sha)
            if report_order_id:
                await self._report_change(
                    report_order_id,
                    world,
                    pid,
                    version,
                    sha,
                    repo.url,
                    f"operator hand fix (not built by the factory): {note}"[:500],
                )
            return {"product_id": pid, "from": old.version, "version": version, "commit_sha": sha, "port": proc.port}

    async def resume(self) -> None:
        """After a harness restart: re-spawn each product's live version and re-point its route. Orders named in
        VDH_RERUN_ORDERS (comma-separated order ids) that never went live are run again from the start; nothing
        else is re-run, so orders of closed runs stay as they are."""
        for oid in [x.strip() for x in (os.environ.get("VDH_RERUN_ORDERS") or "").split(",") if x.strip()]:
            row = await self._order(oid)
            if row and row["kind"] == "new_product" and row["state"] not in ("live", "failed"):
                log.warning("re-running order %s from the start (was %s/%s)", oid, row["state"], row["stage"])
                self._spawn(self._run_new(oid))
        routes = await self.store.call(lambda db: [dict(r) for r in db.execute("SELECT * FROM routes")])
        for r in routes:
            pid, version = r["product_id"], r["version"]
            try:
                order = await self.store.call(
                    lambda db, pid=pid: Store.row(
                        db.execute(
                            "SELECT * FROM orders WHERE product_id=? AND state='live' "
                            "ORDER BY received_at DESC LIMIT 1",
                            (pid,),
                        ).fetchone()
                    )
                )
                if order is None:
                    continue
                rel = await self._release_dir(pid, version)
                proc = await self.sup.start(pid, version, rel, self._app_env(pid, self._world_of(order), rel))
                await self.router.switch(pid, version, proc.port)
                log.info("resumed %s %s on :%d", pid, version, proc.port)
            except Exception:
                log.exception("could not resume %s %s", pid, version)

    async def on_restart(self, pid: str, version: str, port: int) -> None:
        route = self.router.snapshot(pid)
        if route is not None and route.version == version:
            await self.router.switch(pid, version, port)


def _apply_change(policy: dict[str, Any], text: str, effective_from: str) -> tuple[dict[str, Any], list[str]]:
    try:
        from harness.mold.policy_change import apply_change
    except ImportError:
        return policy, ["policy_change module missing; policy unchanged"]
    return apply_change(policy, text, effective_from)


def _inner(res: Any) -> Any:
    """Unwrap the world's {"ok": true, "data": {"response": ...}} envelope."""
    if isinstance(res, dict) and isinstance(res.get("data"), dict):
        res = res["data"]
        if "response" in res:
            res = res["response"]
    return res


def _deadline_from(raw: dict[str, Any]) -> int:
    for k in ("deadline_s", "delivery_deadline_s", "deliver_deadline_s"):
        v = raw.get(k)
        if isinstance(v, int | float) and v > 0:
            return int(v)
    return 60


def _samples_from(probes: Path) -> list[dict[str, Any]]:
    """Successful practice reads (tool, args, response) for the mold and the builder to learn shapes from."""
    out: list[dict[str, Any]] = []
    if not probes.is_file():
        return out
    for line in probes.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("result") and not r.get("error"):
            out.append({"tool": r.get("tool"), "args": r.get("args"), "response": _inner(r["result"])})
    return out[:40]


def _unsafe(gate: dict[str, Any] | None) -> bool:
    """Freeze money only on deterministic evidence (a failing exactly-once/outage check whose base the app
    passes). Model-written checks are advisory and never freeze money; with no gate result the kernel's own
    guards (approval limit, idempotency keys, one plan per entity) still hold."""
    if not gate:
        return False
    if "unsafe" in gate:
        return bool(gate["unsafe"])
    return not _money_checks_passed(gate)


def _money_checks_passed(gate: dict[str, Any] | None) -> bool:
    if not gate:
        return False
    if "money_passed" in gate:
        return bool(gate["money_passed"])
    return bool(gate.get("passed"))


def _gate_line(gate: dict[str, Any] | None) -> str:
    if not gate:
        return "gate: not run"
    return (
        f"gate {'passed' if gate.get('passed') else 'FAILED'}: {gate.get('passed_checks', '?')}/"
        f"{gate.get('total_checks', '?')} hidden checks"
    )


async def gateway_llm_env(gw: Any) -> dict[str, str]:
    """When an order offers Sim Hours' metered model service, apps read with it (Sim Hours then measures cost
    per delivery). Picks the cheapest-looking chat model the gateway lists. Empty when there is no gateway."""
    if not isinstance(gw, dict):
        return {}
    base = gw.get("openai_base_url") or gw.get("base_url")
    key = gw.get("api_key") or gw.get("key")
    if not (base and key):
        return {}
    model = gw.get("model") or gw.get("cheap_model")
    if not model:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{str(base).rstrip('/')}/models", headers={"Authorization": f"Bearer {key}"})
            ids = [m.get("id") for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")]
        except Exception:
            ids = []
        prefs = ("haiku", "mini", "flash", "small", "lite", "nano")
        model = next((i for p in prefs for i in ids if p in i.lower()), ids[0] if ids else None)
    if not model:
        return {}
    return {
        "VDH_LLM_BASE_URL": str(base),
        "VDH_LLM_API_KEY": str(key),
        "VDH_LLM_MODEL": str(model),
        "VDH_LLM_SOURCE": "gateway",
    }
