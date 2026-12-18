"""Generic world double for holdout checks (PLAN.md D6), served over MCP-on-HTTP like the real world.

It has NO domain knowledge. Everything it knows comes from two places:

* the **tool catalogue** (``tools/list`` shape: name + input schema, optionally ``mutating``/``money``/
  ``sample_response`` from the mold's ``services``). A tool is *mutating* if the catalogue says so or
  its schema has an idempotency-key property;
* the check's **WorldSpec**: read fixtures (``match`` on an argument subset → ``returns``), generic cap
  pools, and faults.

Reads answer the first matching fixture. A read tool with fixtures but no match answers a ``not_found``
tool error; a read tool without fixtures answers its ``sample_response`` (or ``{}``).
Mutating calls are validated against the input schema, deduped by idempotency key (same key → the first
result again, recorded as a replay, not a new effect), checked against cap pools, and recorded in the
effect log. A fixture on a mutating tool is a response template (or a refusal when ``status`` ≥ 400).
In response templates ``{{id}}`` becomes a fresh id and ``{{args.<name>}}`` the call's argument.

Faults answer HTTP 503 (or ``status``) at the transport level, so the app's client sees an outage.

One :class:`DoubleServer` serves many doubles at once; the bearer token selects the double, so every
check trial gets a fresh, isolated world.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from harness.examiner.matching import match_args
from harness.examiner.models import WorldSpec

IDEM_RE = re.compile(r"idempot|^idem_?key$|dedupe_?key", re.I)
TEMPLATE_RE = re.compile(r"\{\{\s*(id|args\.[A-Za-z0-9_]+)\s*\}\}")
_JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "object": dict, "array": list}


# ---------------------------------------------------------------- catalogue ---------------------
@dataclass
class ToolSpec:
    name: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    mutating: bool = False
    money: bool = False
    idempotency_param: str | None = None
    sample_response: Any = None
    description: str = ""

    @property
    def props(self) -> dict[str, Any]:
        return (self.input_schema or {}).get("properties") or {}

    def to_mcp(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema or {"type": "object", "properties": {}},
        }


def _idem_param(schema: dict[str, Any]) -> str | None:
    for p in (schema or {}).get("properties") or {}:
        if IDEM_RE.search(p):
            return p
    return None


def catalogue_from(source: Any) -> dict[str, ToolSpec]:
    """Build the catalogue from a tools/list result, a ``{"tools": [...]}`` file, a ``{name: schema}``
    map, or a mold (its ``services``)."""
    out: dict[str, ToolSpec] = {}
    services = getattr(source, "services", None)
    if services is not None:  # a Mold
        for s in services:
            idem = s.idempotency_param or _idem_param(s.input_schema)
            out[s.tool] = ToolSpec(
                s.tool, s.input_schema, bool(s.mutating or idem), s.money, idem, s.sample_response, s.purpose
            )
        return out
    if isinstance(source, dict) and "tools" in source:
        source = source["tools"]
    if isinstance(source, dict):  # {name: schema}
        source = [{"name": k, "inputSchema": v} for k, v in source.items()]
    for t in source or []:
        schema = t.get("inputSchema") or t.get("input_schema") or {}
        idem = t.get("idempotency_param") or _idem_param(schema)
        out[t["name"]] = ToolSpec(
            t["name"],
            schema,
            bool(t.get("mutating") or idem),
            bool(t.get("money")),
            idem,
            t.get("sample_response"),
            t.get("description", ""),
        )
    return out


# ---------------------------------------------------------------- one world ---------------------
class ToolRefusal(Exception):
    """A business error: answered as an ``isError`` tool result."""


class TransportFault(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


@dataclass
class Effect:
    seq: int
    tool: str
    args: dict[str, Any]
    result: Any
    at: float
    key: str | None


class WorldDouble:
    def __init__(self, spec: WorldSpec, catalogue: dict[str, ToolSpec], *, token: str | None = None):
        self.spec = spec
        self.catalogue = catalogue
        self.token = token or "dbl_" + secrets.token_urlsafe(18)
        self.effects: list[Effect] = []
        self.calls: list[dict[str, Any]] = []
        self.refused: list[dict[str, Any]] = []
        self.replays: dict[str, int] = {}
        self.captured: dict[str, Any] = {}
        self._keys: dict[tuple[str, str], Any] = {}
        self._seen: dict[str, int] = {}
        self._fault_left = [f.times for f in spec.faults]
        self._fault_started: list[float | None] = [None for _ in spec.faults]
        self._ids = 0

    # ---------------------------------------------------------------- public for the runner ----
    def effects_of(self, tool: str) -> list[Effect]:
        return [e for e in self.effects if e.tool == tool]

    def snapshot(self) -> dict[str, Any]:
        return {
            "effects": [{"seq": e.seq, "tool": e.tool, "args": e.args} for e in self.effects],
            "refused": self.refused,
            "replays": self.replays,
            "calls": len(self.calls),
        }

    # ---------------------------------------------------------------- dispatch -----------------
    def _new_id(self, tool: str) -> str:
        self._ids += 1
        stem = re.sub(r"[^a-z]", "", tool.split("_")[-1].lower())[:6] or "id"
        return f"{stem}-{self._ids:04d}-{uuid.uuid4().hex[:6]}"

    def take_fault(self, tool: str) -> tuple[int, bool] | None:
        """(HTTP status, reply-lost-after-effect) to fail this call with, or None."""
        self._seen[tool] = self._seen.get(tool, 0) + 1
        n = self._seen[tool]
        now = time.monotonic()
        for i, f in enumerate(self.spec.faults):
            if f.tool != tool or n <= f.after_calls:
                continue
            if f.for_s is not None:
                if self._fault_started[i] is None:
                    self._fault_started[i] = now
                if now - self._fault_started[i] < f.for_s:
                    return f.status, f.lost_reply
                continue
            if self._fault_left[i] > 0:
                self._fault_left[i] -= 1
                return f.status, f.lost_reply
        return None

    def call(self, tool: str, args: dict[str, Any]) -> Any:
        """Run one tool call. Raises ToolRefusal (business error) or TransportFault (503)."""
        args = dict(args or {})
        rec: dict[str, Any] = {"tool": tool, "args": args, "at": time.monotonic()}
        self.calls.append(rec)
        fault = self.take_fault(tool)
        if fault is not None and not fault[1]:
            rec["fault"] = fault[0]
            raise TransportFault(fault[0])
        if fault is not None:  # lost reply: the call takes effect, the client sees an error
            rec["fault"] = f"{fault[0]} after effect"
            with contextlib.suppress(ToolRefusal):
                self._run(tool, args)
            raise TransportFault(fault[0])
        return self._run(tool, args)

    def _run(self, tool: str, args: dict[str, Any]) -> Any:
        spec = self.catalogue.get(tool)
        if spec is None:
            raise ToolRefusal(f"unknown tool {tool}")
        self._validate(spec, args)
        if spec.mutating:
            return self._mutate(spec, args)
        return self._read(spec, args)

    def _validate(self, spec: ToolSpec, args: dict[str, Any]) -> None:
        props = spec.props
        if props:
            extra = sorted(set(args) - set(props))
            if extra:
                raise ToolRefusal(f"invalid arguments: unknown {extra}")
            for k, v in args.items():
                t = (props.get(k) or {}).get("type")
                py = _JSON_TYPES.get(t) if isinstance(t, str) else None
                if py is None or v is None:
                    continue
                if (t in ("integer", "number") and isinstance(v, bool)) or not isinstance(v, py):
                    raise ToolRefusal(f"invalid arguments: {k} must be {t}")
                enum = (props.get(k) or {}).get("enum")
                if enum and v not in enum:
                    raise ToolRefusal(f"invalid arguments: {k} must be one of {enum}")
        missing = [r for r in (spec.input_schema or {}).get("required") or [] if r not in args]
        if missing:
            raise ToolRefusal(f"invalid arguments: missing {missing}")

    def _fixture(self, tool: str, args: dict[str, Any]):
        for fx in self.spec.fixtures.get(tool, []):
            if match_args(fx.match, args):
                return fx
        return None

    def _read(self, spec: ToolSpec, args: dict[str, Any]) -> Any:
        fx = self._fixture(spec.name, args)
        if fx is None:
            if spec.name in self.spec.fixtures:
                raise ToolRefusal("not_found")
            return copy.deepcopy(spec.sample_response) if spec.sample_response is not None else {}
        if fx.status >= 400:
            raise ToolRefusal(_err_text(fx.returns))
        return self._render(fx.returns, args, spec.name)

    def _mutate(self, spec: ToolSpec, args: dict[str, Any]) -> Any:
        kp = spec.idempotency_param
        key = args.get(kp) if kp else None
        if kp and not key:
            raise ToolRefusal(f"{kp} is required")
        if key is not None and (spec.name, str(key)) in self._keys:
            self.replays[spec.name] = self.replays.get(spec.name, 0) + 1
            return copy.deepcopy(self._keys[(spec.name, str(key))])
        fx = self._fixture(spec.name, args)
        if fx is not None and fx.status >= 400:
            self.refused.append({"tool": spec.name, "args": args, "error": _err_text(fx.returns)})
            raise ToolRefusal(_err_text(fx.returns))
        self._check_caps(spec.name, args)
        if fx is not None:
            result = self._render(fx.returns, args, spec.name)
        elif spec.sample_response is not None:
            result = self._fill_ids(copy.deepcopy(spec.sample_response), spec.name)
        else:
            result = {"ok": True, "id": self._new_id(spec.name), "status": "ok"}
        if key is not None:
            self._keys[(spec.name, str(key))] = copy.deepcopy(result)
        self.effects.append(
            Effect(
                len(self.effects) + 1, spec.name, args, result, time.monotonic(), str(key) if key is not None else None
            )
        )
        self._capture(spec.name, result)
        return result

    def _check_caps(self, tool: str, args: dict[str, Any]) -> None:
        for name, pool in self.spec.caps.items():
            if tool not in pool.tools or not match_args(pool.match, args):
                continue
            amount = args.get(pool.arg)
            if not isinstance(amount, int | float) or isinstance(amount, bool):
                continue
            used = sum(
                e.args.get(pool.arg) or 0
                for e in self.effects
                if e.tool in pool.tools and match_args(pool.match, e.args)
            )
            if amount < 0 or used + amount > pool.max:
                self.refused.append({"tool": tool, "args": args, "error": pool.error, "pool": name})
                raise ToolRefusal(pool.error)

    def _capture(self, tool: str, result: Any) -> None:
        if not isinstance(result, dict):
            return
        for k, v in result.items():
            if isinstance(v, str | int) and not isinstance(v, bool) and (k == "id" or k.endswith("_id")):
                self.captured.setdefault(k, v)
                self.captured.setdefault(f"{tool}.{k}", v)

    # ---------------------------------------------------------------- templates ----------------
    def _render(self, value: Any, args: dict[str, Any], tool: str) -> Any:
        ident: list[str] = []

        def one(s: str) -> Any:
            m = TEMPLATE_RE.fullmatch(s.strip())
            if m:  # whole-string template keeps the argument's type
                return sub(m)

            return TEMPLATE_RE.sub(lambda mm: str(sub(mm)), s)

        def sub(m: re.Match) -> Any:
            name = m.group(1)
            if name == "id":
                if not ident:
                    ident.append(self._new_id(tool))
                return ident[0]
            return args.get(name[5:], "")

        def walk(v: Any) -> Any:
            if isinstance(v, str):
                return one(v)
            if isinstance(v, dict):
                return {k: walk(x) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x) for x in v]
            return v

        return walk(copy.deepcopy(value))

    def _fill_ids(self, value: Any, tool: str) -> Any:
        if isinstance(value, dict):
            return {
                k: (
                    self._new_id(tool)
                    if (k == "id" or k.endswith("_id")) and isinstance(v, str)
                    else self._fill_ids(v, tool)
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._fill_ids(v, tool) for v in value]
        return value


def _err_text(returns: Any) -> str:
    if isinstance(returns, str):
        return returns
    if isinstance(returns, dict) and isinstance(returns.get("error"), str):
        return returns["error"]
    return json.dumps(returns, default=str)


# ---------------------------------------------------------------- HTTP server -------------------
class DoubleServer:
    """One MCP-over-HTTP endpoint for many doubles; the bearer token picks the double."""

    def __init__(self, host: str = "127.0.0.1"):
        self.host = host
        self.port: int | None = None
        self.doubles: dict[str, WorldDouble] = {}
        self._server = None
        self._task: asyncio.Task | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    def register(self, double: WorldDouble) -> WorldDouble:
        self.doubles[double.token] = double
        return double

    def unregister(self, double: WorldDouble) -> None:
        self.doubles.pop(double.token, None)

    def app(self) -> Starlette:
        async def mcp(req: Request) -> Response:
            auth = req.headers.get("authorization", "")
            tok = auth[7:] if auth.lower().startswith("bearer ") else ""
            dbl = self.doubles.get(tok)
            if dbl is None:
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            try:
                msg = await req.json()
            except ValueError:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400
                )
            method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
            if mid is None:
                return Response(status_code=202)
            headers: dict[str, str] = {}
            if method == "initialize":
                headers["mcp-session-id"] = uuid.uuid4().hex
                result: Any = {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "vdh-double", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": [t.to_mcp() for t in dbl.catalogue.values()]}
            elif method == "tools/call":
                tool = str(params.get("name", ""))
                try:
                    out = dbl.call(tool, params.get("arguments") or {})
                    result = {
                        "content": [{"type": "text", "text": json.dumps(out, default=str)}],
                        "structuredContent": out if isinstance(out, dict) else {"result": out},
                        "isError": False,
                    }
                except TransportFault as e:
                    return JSONResponse({"error": "service unavailable"}, status_code=e.status)
                except ToolRefusal as e:
                    result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            elif method == "ping":
                result = {}
            else:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
                )
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": result}, headers=headers)

        return Starlette(routes=[Route("/mcp", mcp, methods=["POST"]), Route("/", mcp, methods=["POST"])])

    async def start(self) -> DoubleServer:
        import uvicorn

        config = uvicorn.Config(
            self.app(), host=self.host, port=0, log_level="warning", lifespan="off", access_log=False
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(200):
            if self._server.started:
                break
            if self._task.done():
                self._task.result()
            await asyncio.sleep(0.01)
        sock = self._server.servers[0].sockets[0]
        self.port = sock.getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._task, 5)
        self._server = self._task = None

    async def __aenter__(self) -> DoubleServer:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()
