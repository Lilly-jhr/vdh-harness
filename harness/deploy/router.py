"""Product → live version routing table (PLAN.md D2, D7).

* ``snapshot(product)`` is taken **once, at a delivery's arrival**. A request that started on v1
  finishes on v1, even if the route switches while it runs.
* ``switch`` is atomic: one in-memory assignment under a lock, persisted in the same step. The epoch
  increases on every switch.
* Per-version in-flight counters let blue-green drain the old version before stopping it.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass

from harness.jsonutil import iso, utcnow
from harness.store import Store


@dataclass(frozen=True)
class Route:
    product_id: str
    version: str
    port: int
    epoch: int


class Router:
    def __init__(self, store: Store):
        self.store = store
        self._routes: dict[str, Route] = {}
        self._lock = asyncio.Lock()
        self._inflight: dict[tuple[str, str], int] = defaultdict(int)
        self._idle: dict[tuple[str, str], asyncio.Event] = {}

    async def load(self) -> None:
        rows = await self.store.call(lambda db: [dict(r) for r in db.execute("SELECT * FROM routes")])
        self._routes = {r["product_id"]: Route(r["product_id"], r["version"], r["port"], r["epoch"]) for r in rows}

    def snapshot(self, product_id: str) -> Route | None:
        return self._routes.get(product_id)

    async def switch(self, product_id: str, version: str, port: int) -> Route:
        async with self._lock:
            prev = self._routes.get(product_id)
            new = Route(product_id, version, port, (prev.epoch + 1) if prev else 1)

            def _persist(db):
                db.execute(
                    "INSERT INTO routes(product_id, version, port, epoch, updated_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(product_id) DO UPDATE SET version=excluded.version, port=excluded.port, "
                    "epoch=excluded.epoch, updated_at=excluded.updated_at",
                    (product_id, version, port, new.epoch, iso(utcnow())),
                )

            await self.store.call(_persist)
            self._routes[product_id] = new  # the switch: every arrival after this line sees `new`
            return new

    # ------------------------------------------------------------------ in-flight tracking ------
    @asynccontextmanager
    async def serving(self, route: Route):
        key = (route.product_id, route.version)
        self._inflight[key] += 1
        self._idle.setdefault(key, asyncio.Event()).clear()
        try:
            yield
        finally:
            self._inflight[key] -= 1
            if self._inflight[key] == 0:
                self._idle[key].set()

    def inflight(self, product_id: str, version: str) -> int:
        return self._inflight[(product_id, version)]

    async def wait_idle(self, product_id: str, version: str, timeout_s: float) -> bool:
        key = (product_id, version)
        if self._inflight[key] == 0:
            return True
        ev = self._idle.setdefault(key, asyncio.Event())
        try:
            await asyncio.wait_for(ev.wait(), timeout_s)
            return True
        except TimeoutError:
            return False
