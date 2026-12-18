"""Product-version process supervisor (PLAN.md D1, P2.9).

Each released version runs as its own subprocess,
``<python> -m app.main --port P --host 127.0.0.1``, with the release directory as its working
directory and ``PYTHONPATH``. That gives real isolation between versions (blue-green), and it needs
no Docker inside the sandbox.

* Ports come from a pool (default 18000–18999). A port is probed by binding before use.
* Readiness means ``GET /readyz`` returns 200 within ``ready_timeout_s``.
* Logs go to ``$WORKDIR/logs/apps/<product>-<version>.log``.
* ``watch()`` restarts a live version that died (at most ``max_restarts`` times). While it is down,
  the front door answers ``deferred`` and re-drives.
* State is kept in the ``versions`` table, so a restarted harness re-spawns the live versions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from harness.jsonutil import iso, utcnow
from harness.store import Store

log = logging.getLogger("vdh.supervisor")


@dataclass
class Proc:
    product_id: str
    version: str
    port: int
    release_dir: Path
    env: dict[str, str]
    process: asyncio.subprocess.Process
    restarts: int = 0
    stopping: bool = False
    log_path: Path = field(default_factory=Path)


class StartError(RuntimeError):
    pass


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class Supervisor:
    def __init__(
        self,
        store: Store,
        workdir: Path,
        *,
        port_range: tuple[int, int] = (18000, 18999),
        ready_timeout_s: float = 30.0,
        max_restarts: int = 3,
        python: str = sys.executable,
    ):
        self.store, self.workdir = store, Path(workdir)
        self.port_range, self.ready_timeout_s, self.max_restarts = port_range, ready_timeout_s, max_restarts
        self.python = python
        self.procs: dict[tuple[str, str], Proc] = {}
        self._used: set[int] = set()
        self._http = httpx.AsyncClient(timeout=2.0)

    def _alloc_port(self) -> int:
        lo, hi = self.port_range
        for p in range(lo, hi + 1):
            if p not in self._used and _port_free(p):
                self._used.add(p)
                return p
        raise StartError("no free port in pool")

    async def start(self, product_id: str, version: str, release_dir: Path, env: dict[str, str]) -> Proc:
        key = (product_id, version)
        if key in self.procs and self.procs[key].process.returncode is None:
            return self.procs[key]
        port = self._alloc_port()
        logdir = self.workdir / "logs" / "apps"
        logdir.mkdir(parents=True, exist_ok=True)
        log_path = logdir / f"{product_id}-{version}.log"
        child_env = {
            # minimal env: nothing from the harness's own environment leaks into apps (no GitHub/model keys)
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(release_dir),
            "PYTHONUNBUFFERED": "1",
            "VDH_PRODUCT_ID": product_id,
            "VDH_VERSION": version,
            **env,
        }
        fh = open(log_path, "ab")  # noqa: SIM115 - handed to the child; closed when the child exits
        try:
            proc = await asyncio.create_subprocess_exec(
                self.python,
                "-m",
                "app.main",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                cwd=str(release_dir),
                env=child_env,
                stdout=fh,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            fh.close()
        p = Proc(product_id, version, port, Path(release_dir), env, proc, log_path=log_path)
        self.procs[key] = p
        await self._record(p, "starting")
        if not await self._wait_ready(p):
            await self.stop(product_id, version, grace_s=2)
            await self._record(p, "failed")
            raise StartError(f"{product_id} {version} not ready within {self.ready_timeout_s}s; see {log_path}")
        await self._record(p, "running")
        log.info("started %s %s on :%d (pid %d)", product_id, version, port, proc.pid)
        return p

    async def _wait_ready(self, p: Proc) -> bool:
        deadline = asyncio.get_running_loop().time() + self.ready_timeout_s
        while asyncio.get_running_loop().time() < deadline:
            if p.process.returncode is not None:
                return False
            with contextlib.suppress(httpx.HTTPError):
                r = await self._http.get(f"http://127.0.0.1:{p.port}/readyz")
                if r.status_code == 200:
                    return True
            await asyncio.sleep(0.1)
        return False

    async def stop(self, product_id: str, version: str, *, grace_s: float = 10.0) -> None:
        p = self.procs.get((product_id, version))
        if p is None:
            return
        p.stopping = True
        if p.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(p.process.wait(), grace_s)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(p.process.pid, signal.SIGKILL)
                await p.process.wait()
        self._used.discard(p.port)
        self.procs.pop((product_id, version), None)
        await self._record(p, "stopped")

    async def drain(self, product_id: str, version: str) -> None:
        """Ask a version to stop claiming background work (kernel ``/admin/drain``); best effort."""
        p = self.procs.get((product_id, version))
        if p is not None:
            with contextlib.suppress(httpx.HTTPError):
                await self._http.post(f"http://127.0.0.1:{p.port}/admin/drain")

    def port_of(self, product_id: str, version: str) -> int | None:
        p = self.procs.get((product_id, version))
        return p.port if p else None

    async def watch(self, on_restart) -> None:
        """Restart crashed versions (≤ max_restarts). Runs until cancelled."""
        while True:
            await asyncio.sleep(0.5)
            for p in list(self.procs.values()):
                if p.stopping or p.process.returncode is None:
                    continue
                if p.restarts >= self.max_restarts:
                    log.error("%s %s crashed %d times; giving up", p.product_id, p.version, p.restarts)
                    await self._record(p, "crashed")
                    self.procs.pop((p.product_id, p.version), None)
                    continue
                log.warning("%s %s exited (%s); restarting", p.product_id, p.version, p.process.returncode)
                self.procs.pop((p.product_id, p.version), None)
                self._used.discard(p.port)
                try:
                    q = await self.start(p.product_id, p.version, p.release_dir, p.env)
                    q.restarts = p.restarts + 1
                    await on_restart(p.product_id, p.version, q.port)
                except StartError as e:
                    log.error("restart failed: %s", e)

    async def close(self) -> None:
        for p in list(self.procs.values()):
            await self.stop(p.product_id, p.version, grace_s=3)
        await self._http.aclose()

    async def _record(self, p: Proc, state: str) -> None:
        now = iso(utcnow())

        def _w(db):
            db.execute(
                "INSERT INTO versions(product_id, version, port, pid, state, release_dir, started_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(product_id, version) DO UPDATE SET port=excluded.port, "
                "pid=excluded.pid, state=excluded.state, release_dir=excluded.release_dir, "
                "stopped_at=CASE WHEN excluded.state IN ('stopped','failed','crashed') THEN ? ELSE NULL END",
                (p.product_id, p.version, p.port, p.process.pid, state, str(p.release_dir), now, now),
            )

        await self.store.call(_w)
