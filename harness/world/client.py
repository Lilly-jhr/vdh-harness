"""World MCP client: JSON-RPC over Streamable HTTP with a bearer token (factory or app token).

Plain httpx instead of the SDK session layer: one POST per call, JSON or SSE replies, an
``Mcp-Session-Id`` kept if the server issues one, and retries on 429/5xx/transport errors.
Tokens are held in memory only and never logged.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
from typing import Any

import httpx

log = logging.getLogger("vdh.world")

PROTOCOL_VERSION = "2025-06-18"
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class WorldError(RuntimeError):
    def __init__(self, tool: str, message: str, *, retryable: bool = False, data: Any = None):
        super().__init__(f"{tool}: {message}")
        self.tool, self.message, self.retryable, self.data = tool, message, retryable, data


class WorldClient:
    def __init__(self, mcp_url: str, token: str, *, timeout_s: float = 30.0, max_attempts: int = 4):
        self.url = mcp_url
        self._token = token
        self.max_attempts = max_attempts
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=10.0))
        self._ids = itertools.count(1)
        self._session_id: str | None = None
        self._init_lock = asyncio.Lock()
        self._initialised = False

    async def __aenter__(self) -> WorldClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ public ----------------
    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Call a world tool. Returns structured content, else the parsed JSON text, else the text."""
        res = await self._rpc("tools/call", {"name": tool, "arguments": args or {}}, label=tool)
        if res.get("isError"):
            text = _text_of(res)
            raise WorldError(tool, text or "tool error", retryable=_looks_retryable(text), data=_parse(text))
        if res.get("structuredContent") is not None:
            sc = res["structuredContent"]
            # servers wrap non-object results as {"result": ...}
            return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
        return _parse(_text_of(res))

    async def list_tools(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            res = await self._rpc("tools/list", {"cursor": cursor} if cursor else {}, label="tools/list")
            out.extend(res.get("tools", []))
            cursor = res.get("nextCursor")
            if not cursor:
                return out

    # ------------------------------------------------------------------ transport -------------
    async def _ensure_init(self) -> None:
        if self._initialised:
            return
        async with self._init_lock:
            if self._initialised:
                return
            params = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "vdh", "version": "0.1"},
            }
            await self._post(
                {"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize", "params": params}, "initialize"
            )
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, "initialized", expect=False)
            self._initialised = True

    async def _rpc(self, method: str, params: dict[str, Any], *, label: str) -> dict[str, Any]:
        await self._ensure_init()
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        return await self._post(msg, label)

    async def _post(self, msg: dict[str, Any], label: str, *, expect: bool = True) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        last: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                r = await self._http.post(self.url, json=msg, headers=headers)
                if sid := r.headers.get("mcp-session-id"):
                    self._session_id = sid
                    headers["Mcp-Session-Id"] = sid
                if r.status_code == 404 and self._session_id and msg.get("method") != "initialize":
                    # session expired on the server: start a new one and retry
                    self._session_id, self._initialised = None, False
                    headers.pop("Mcp-Session-Id", None)
                    await self._ensure_init()
                    if self._session_id:
                        headers["Mcp-Session-Id"] = self._session_id
                    continue
                if r.status_code in RETRY_STATUS:
                    raise WorldError(label, f"HTTP {r.status_code}", retryable=True)
                if r.status_code >= 400:
                    raise WorldError(label, f"HTTP {r.status_code}: {r.text[:300]}")
                if not expect:
                    return {}
                body = _decode(r)
                if "error" in body:
                    err = body["error"]
                    raise WorldError(label, str(err.get("message", err)), data=err.get("data"))
                return body.get("result", {})
            except (httpx.TransportError, WorldError) as e:
                if isinstance(e, WorldError) and not e.retryable:
                    raise
                last = e
                if attempt < self.max_attempts:
                    await asyncio.sleep(min(8.0, 2.0 * 2 ** (attempt - 1)) + random.random() * 0.25)  # noqa: S311  # 2, 4, 8 s
        raise WorldError(label, f"gave up after {self.max_attempts} attempts: {last}", retryable=True)


def _decode(r: httpx.Response) -> dict[str, Any]:
    ctype = r.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        last: dict[str, Any] = {}
        for block in r.text.split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if data:
                obj = json.loads(data)
                if "result" in obj or "error" in obj:
                    last = obj
        return last
    return r.json() if r.content else {}


def _text_of(res: dict[str, Any]) -> str:
    return "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")


def _parse(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def _looks_retryable(text: str) -> bool:
    t = (text or "").lower()
    return any(s in t for s in ("503", "unavailable", "timeout", "timed out", "try again", "outage", "429"))
