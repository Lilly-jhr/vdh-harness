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


def _git_head() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class ChangeHold:
    """Customer deliveries that arrive during a change-over wait for the new version (PLAN.md D7)."""

    kinds = frozenset({"ticket.created"})

    def __init__(self) -> None:
        self._active: dict[str, tuple[datetime, float]] = {}

    def start(self, product_id: str, change_virtual_now: datetime) -> None:
        self._active[product_id] = (change_virtual_now, asyncio.get_running_loop().time())

    def release(self, product_id: str) -> None:
        self._active.pop(product_id, None)

    async def __call__(self, product_id: str, d: Any) -> bool:
        h = self._active.get(product_id)
        if h is None or d.kind not in self.kinds:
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
    ):
        self.store, self.box, self.router, self.sup = store, box, router, supervisor
        self.workdir, self.repo_url, self.hold = Path(workdir), repo_url, hold
        self.webhook_base = webhook_base
        self.llm_env = llm_env or {}
        self.template = template if (TEMPLATES / template).is_dir() else FALLBACK_TEMPLATE
        self._tasks: set[asyncio.Task[None]] = set()
        self._product_locks: dict[str, asyncio.Lock] = {}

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
                    analysis = await self._analyse(order_id, world)
                    await self._set(order_id, "discovering", "probe", "reading the practice services")
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(90):
                            await run_probes(world, analysis.get("tools") or [],
                                             self.workdir / "orders" / order_id / "probes.jsonl")
                    await self._set(order_id, "discovering", "discover", "asking the client's people")
                    n = await run_discovery(world, analysis.get("view"), self._conv_path(pid, order_id),
                                            max_questions=DISCOVERY_BUDGET,
                                            policy_text=policy_text_of(analysis.get("policy_pages")))
                    await self._set(order_id, "building", "review", f"{n} questions asked; reviewing the policy")
                    policy = await self._review_gate(order_id)
                else:
                    log.info("order %s: synthetic world url; skipping world calls (contract check)", order_id)

                version = "1.0.0"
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
                    await self._world_call(world, "mark_build_complete",
                                           {"order_id": external_id(order_id), "release": release}, log_to=order_id)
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
                if world_is_live(world["mcp_url"]):
                    await self._set(order_id, "discovering", "change.discover", "clarifying the change")
                    prod = await self._product(pid)
                    view_p = self.workdir / "orders" / (prod or {}).get("created_order_id", "") / "view.json"
                    view = json.loads(view_p.read_text()) if view_p.is_file() else None
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(12):  # shift traffic is held meanwhile; keep it short
                            await run_discovery(world, view, self._conv_path(pid, order_id), max_questions=4,
                                                change_text=row["request_text"] or "")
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

    async def _analyse(self, order_id: str, world: dict[str, Any]) -> dict[str, Any]:
        """Save view, tools/list and the policy pages to the order dir; return what was read."""
        out = self.workdir / "orders" / order_id
        out.mkdir(parents=True, exist_ok=True)
        got: dict[str, Any] = {}
        async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=20) as wc:
            for name, coro in (("tools", wc.list_tools()), ("view", wc.call("view", {}))):
                try:
                    got[name] = await coro
                except WorldError as e:
                    log.warning("analyse %s: %s failed: %s", order_id, name, e)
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
            (out / f"{name}.json").write_text(json.dumps(val, indent=1, default=str))
        return got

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
        async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=30, max_attempts=6) as wc:
            log.info("factory %s(%s)", tool, sorted(args))
            res = await wc.call(tool, args)
            self._event(log_to, {"world_call": tool, "args": args, "result": res})
            if isinstance(res, dict) and res.get("ok") is False:  # the world's refusal envelope
                raise WorldError(tool, json.dumps(res.get("error") or res, default=str)[:500])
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

    def _app_env(self, pid: str, world: dict[str, Any], rel: Path) -> dict[str, str]:
        pdir = self.workdir / "products" / pid
        (pdir / "logs").mkdir(parents=True, exist_ok=True)
        return {
            "VDH_WORLD_MCP_URL": world["mcp_url"],
            "VDH_APP_TOKEN": world["app_token"],
            "VDH_STATE_DB": str(pdir / "state.db"),
            "VDH_POLICY_PATH": str(rel / "policy.json"),
            "VDH_LOG_DIR": str(pdir / "logs"),
            **self.llm_env,
        }

    def _release(self, pid: str, version: str, notes: str) -> dict[str, Any]:
        rel: dict[str, Any] = {"product_id": pid, "version": version, "notes": notes[:2000]}
        if self.repo_url.startswith("https://") and "<" not in self.repo_url:
            rel["repo_url"] = self.repo_url
        if sha := _git_head():
            rel["commit_sha"] = sha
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
        return {"mcp_url": w["mcp_url"], "factory_token": w["factory_token"], "app_token": w["app_token"],
                "webhook_secret": w.get("webhook_secret")}

    async def webhook_secret_for(self, pid: str) -> str | None:
        row = await self.store.call(lambda db: Store.row(db.execute(
            "SELECT * FROM orders WHERE product_id=? AND kind='new_product' ORDER BY received_at DESC LIMIT 1",
            (pid,)).fetchone()))
        return self._world_of(row).get("webhook_secret") if row else None

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _order_by_external(self, ext: str) -> dict[str, Any] | None:
        """order_status carries only Sim Hours' order id: take the newest run's order with that id."""
        return await self.store.call(lambda db: Store.row(db.execute(
            "SELECT * FROM orders WHERE order_id=? OR (length(order_id) > length(?) + 2 AND "
            "substr(order_id, length(order_id) - length(?) - 1) = '__' || ?) ORDER BY received_at DESC LIMIT 1",
            (ext, ext, ext, ext)).fetchone()))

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

    # ------------------------------------------------------------------ restart ----------------
    async def resume(self) -> None:
        """After a harness restart: re-spawn each product's live version and re-point its route."""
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
