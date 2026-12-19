"""World access for the app (app token only).

``World`` is used by the kernel's engine and is the only object that may call tools that change
something. Domain code gets ``ReadOnlyWorld`` (``ctx.world``): calling a mutating tool through it
raises, so a decision can only change the world by returning a Plan the engine executes.

A tool is *mutating* if its input schema has an idempotency-key parameter (every world tool that
changes something takes one) or if params.json lists it under ``_kernel.mutating_tools``.
Results come back unwrapped from Sim Hours' ``{"ok", "data": {"status", "response"}}`` envelope; a
refusal raises :class:`WorldError` (``retryable`` for 503s, timeouts and outages).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any, Protocol

log = logging.getLogger("kernel.world")

IDEMPOTENCY_PARAMS = ("idempotency_key", "idempotencyKey", "idem_key", "request_key")


class WorldError(RuntimeError):
    def __init__(self, tool: str, message: str, *, retryable: bool = False, data: Any = None):
        super().__init__(f"{tool}: {message}")
        self.tool, self.message, self.retryable, self.data = tool, message, retryable, data


class Client(Protocol):
    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any: ...
    async def list_tools(self) -> list[dict[str, Any]]: ...


def _looks_retryable(text: str) -> bool:
    t = text.lower()
    return any(
        s in t
        for s in (
            "503",
            "unavailable",
            "timeout",
            "timed out",
            "outage",
            "try again",
            "429",
            "temporarily",
            "rate limit",
        )
    )


def open_envelope(tool: str, res: Any) -> Any:
    if not (isinstance(res, dict) and "ok" in res and ("data" in res or "error" in res)):
        return res
    data = res.get("data")
    if res.get("ok") is False or (
        isinstance(data, dict) and str(data.get("status", "ok")).lower() not in ("ok", "success", "accepted", "done")
    ):
        err = res.get("error") or (data.get("error") if isinstance(data, dict) else None) or data
        text = err if isinstance(err, str) else json.dumps(err, default=str)
        raise WorldError(tool, text[:500], retryable=_looks_retryable(text), data=err)
    if isinstance(data, dict) and "response" in data:
        return data["response"]
    return data if data is not None else res


class World:
    def __init__(self, client: Client, *, extra_mutating: list[str] | None = None):
        self.client = client
        self._schemas: dict[str, dict] | None = None
        self.extra_mutating = set(extra_mutating or [])
        self.on_call: Callable[[dict], None] | None = None

    async def schemas(self) -> dict[str, dict]:
        if self._schemas is None:
            try:
                tools = await self.client.list_tools()
            except Exception as e:  # keep working without the catalogue
                log.warning("tools/list failed: %s", e)
                return {}
            self._schemas = {
                t["name"]: (t.get("inputSchema") or t.get("input_schema") or {})
                for t in tools
                if isinstance(t, dict) and t.get("name")
            }
        return self._schemas

    async def idempotency_param(self, tool: str) -> str | None:
        props = ((await self.schemas()).get(tool) or {}).get("properties") or {}
        return next((p for p in IDEMPOTENCY_PARAMS if p in props), None)

    async def is_mutating(self, tool: str) -> bool:
        return tool in self.extra_mutating or await self.idempotency_param(tool) is not None

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        args = dict(args or {})
        rec: dict[str, Any] = {"tool": tool, "args": args}
        try:
            res = await self.client.call(tool, args)
            out = open_envelope(tool, res)
            rec["ok"] = True
            return out
        except WorldError as e:
            rec.update(ok=False, error=e.message[:300], retryable=e.retryable)
            raise
        except Exception as e:
            retry = getattr(e, "retryable", None)
            msg = str(getattr(e, "message", e))
            rec.update(ok=False, error=msg[:300])
            raise WorldError(
                tool,
                msg[:500],
                retryable=bool(retry) if retry is not None else (not msg.strip() or _looks_retryable(msg)),
                data=getattr(e, "data", None),
            ) from e
        finally:
            if self.on_call:
                self.on_call(rec)


class ReadOnlyWorld:
    """What domain code sees as ``ctx.world``: reads only."""

    def __init__(self, world: World):
        self._w = world
        self.failed_reads: list[str] = []  # reads that failed for a passing reason (outage, timeout, empty error)

    async def read(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        if await self._w.is_mutating(tool):
            raise PermissionError(f"{tool} changes the world; return it as a Step in a Plan instead")
        try:
            return await self._w.call(tool, args)
        except WorldError as e:
            if e.retryable:
                self.failed_reads.append(f"{tool}: {e.message[:120]}")
            raise

    async def tools(self) -> dict[str, dict]:
        return dict(await self._w.schemas())
