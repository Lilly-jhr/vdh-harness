"""Claude Code CLI as the builder, headless and jailed (PLAN.md D5 adapters, D6.2 builder confinement).

``run_claude_code(prompt, ws=..., model=..., max_turns=...)`` runs::

    claude -p <prompt> --output-format stream-json --verbose --model <m> --max-turns N
           --permission-mode acceptEdits --allowedTools ... --disallowedTools WebFetch,WebSearch

inside bubblewrap:

* the product workspace is bound read-write and is the working directory
* ``/usr`` (and the ``/bin``, ``/lib*``, ``/sbin`` symlinks), ``/etc`` and the systemd resolver dir are
  read-only; the claude binary is bound read-only at its real path
* a dedicated Claude config dir (``CLAUDE_CONFIG_DIR``) holding a copy of the user's login
  (``.credentials.json`` only, mode 0600) plus a minimal ``.claude.json``; nothing else from ``$HOME``
* ``/tmp`` and ``$HOME`` are tmpfs; the network namespace is shared (it must reach Anthropic); every
  other namespace is new
* ``~/.vdh`` (harness.db, secrets, the examiner dir), the harness repo and ``.env`` are never bound;
  the env is cleared and rebuilt from an allowlist (no GitHub, world, DashScope or Sim Hours keys)

The stream-json transcript is written next to the workspace (never inside it). The final ``result``
event gives ``usage``, ``total_cost_usd``, ``num_turns`` and ``modelUsage``; ``to_call_result``
turns it into a ``CallResult`` that the ledger records with ``cost_basis = subscription_notional``
(Claude Code's API-equivalent figure under a subscription login, not cash).

Login refresh: the copied OAuth login may be refreshed by Claude Code inside the jail, which rotates
the refresh token. Before each run the newer of (user copy, jail copy) is used, and after the run a
newer jail copy is written back to the user's file, so neither side is left with a dead refresh token.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.jsonutil import money, utcnow

BWRAP = "/usr/bin/bwrap"
REPO_ROOT = Path(__file__).resolve().parents[3]
# the only built-in tools the builder gets (``--tools``); everything else (agents, cron, remote triggers,
# notifications, skills, ...) is not even loaded. Bash is confined by the jail.
DEFAULT_ALLOWED_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
DISALLOWED_TOOLS = ("WebFetch", "WebSearch")
# env names never passed into the jail even if requested through extra_env
_FORBIDDEN_ENV_MARKERS = (
    "GH_",
    "GITHUB",
    "SIMHOURS",
    "DASHSCOPE",
    "WORLD",
    "FERNET",
    "VDH_",
    "AWS_",
    "OPENAI",
    "ANTHROPIC_API_KEY",
    "FREE_TIER",
    "TOKEN",
    "SECRET",
    "PASSWORD",
)
JAIL_HOME = "/tmp/home"  # noqa: S108 - a tmpfs inside the jail


class JailError(RuntimeError):
    pass


# ------------------------------------------------------------------------------- login copy -------
def user_claude_config_dir() -> Path:
    return Path(os.environ.get("VDH_CLAUDE_SOURCE_CONFIG_DIR") or Path.home() / ".claude")


def _expires_at(path: Path) -> int:
    try:
        return int(json.loads(path.read_text())["claudeAiOauth"]["expiresAt"])
    except (OSError, ValueError, KeyError, TypeError):
        return -1


def _write_0600(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def prepare_cc_home(cc_home: Path, source: Path | None = None) -> Path:
    """Create the jail's Claude config dir with the newest copy of the user's login. Never logs it."""
    source = source or user_claude_config_dir()
    cc_home.mkdir(parents=True, exist_ok=True)
    os.chmod(cc_home, 0o700)
    src_cred, dst_cred = source / ".credentials.json", cc_home / ".credentials.json"
    if not src_cred.is_file() and not dst_cred.is_file():
        raise JailError(f"no Claude Code login found ({src_cred} is missing); run `claude` and log in first")
    if src_cred.is_file() and _expires_at(src_cred) >= _expires_at(dst_cred):
        _write_0600(dst_cred, src_cred.read_bytes())
    state = cc_home / ".claude.json"
    if not state.exists():
        minimal: dict[str, Any] = {"hasCompletedOnboarding": True}
        user_state = source.parent / ".claude.json" if source == Path.home() / ".claude" else source / ".claude.json"
        try:
            acct = json.loads(user_state.read_text()).get("oauthAccount")
            if acct:
                minimal["oauthAccount"] = acct
        except (OSError, ValueError):
            pass
        _write_0600(state, json.dumps(minimal).encode())
    return cc_home


def sync_back_credentials(cc_home: Path, source: Path | None = None) -> bool:
    """If Claude Code refreshed the login inside the jail, copy it back (newest wins). True if copied."""
    source = source or user_claude_config_dir()
    jail, user = cc_home / ".credentials.json", source / ".credentials.json"
    if jail.is_file() and user.parent.is_dir() and _expires_at(jail) > _expires_at(user):
        _write_0600(user, jail.read_bytes())
        return True
    return False


# ------------------------------------------------------------------------------- jail -------------
@dataclass
class Jail:
    ws: Path  # bound read-write; cwd
    cc_home: Path | None = None  # bound read-write; CLAUDE_CONFIG_DIR
    ro_binds: list[Path] = field(default_factory=list)  # extra read-only paths (claude binary, uv, ...)
    extra_env: dict[str, str] = field(default_factory=dict)
    share_net: bool = True
    venv: Path | None = None  # bound read-only; its bin/ goes first on PATH (python, pytest)

    def env(self) -> dict[str, str]:
        path = "/usr/local/bin:/usr/bin:/bin"
        if self.venv is not None:
            path = f"{self.venv}/bin:{path}"
        env = {
            "PATH": path,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": JAIL_HOME,
            "TMPDIR": "/tmp",  # noqa: S108 - jail tmpfs
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
            "DISABLE_AUTOUPDATER": "1",
        }
        if self.cc_home is not None:
            env["CLAUDE_CONFIG_DIR"] = str(self.cc_home)
        for k, v in self.extra_env.items():
            if any(m in k.upper() for m in _FORBIDDEN_ENV_MARKERS):
                raise JailError(f"refusing to pass {k} into the builder jail")
            env[k] = v
        return env

    def argv(self, inner: list[str]) -> list[str]:
        if not Path(BWRAP).exists():
            raise JailError(f"{BWRAP} not found; the builder must not run unconfined")
        ws = self.ws.resolve()
        a = [BWRAP, "--unshare-all"]
        if self.share_net:
            a.append("--share-net")
        a += ["--die-with-parent", "--new-session", "--clearenv"]
        a += ["--ro-bind", "/usr", "/usr"]
        for link in ("bin", "lib", "lib64", "sbin"):
            p = Path("/") / link
            if p.is_symlink():
                a += ["--symlink", os.readlink(p), str(p)]
            elif p.is_dir():
                a += ["--ro-bind", str(p), str(p)]
        a += ["--ro-bind", "/etc", "/etc"]
        for extra in ("/run/systemd/resolve", "/var/lib/ca-certificates"):
            if Path(extra).is_dir():
                a += ["--ro-bind", extra, extra]
        a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", JAIL_HOME]  # noqa: S108
        ro = list(self.ro_binds)
        if self.venv is not None:
            ro += venv_binds(self.venv)
        for p in ro:
            p = Path(p)
            # bind at the given (absolute) path: symlinked dirs like uv's "cpython-3.12-…" alias must exist too
            a += ["--ro-bind", str(p.resolve()), str(p.absolute())]
            if p.is_symlink() or p.resolve() != p.absolute():
                a += ["--ro-bind", str(p.resolve()), str(p.resolve())]
        a += ["--bind", str(ws), str(ws)]
        if self.cc_home is not None:
            cc = self.cc_home.resolve()
            a += ["--bind", str(cc), str(cc)]
        for k, v in self.env().items():
            a += ["--setenv", k, v]
        a += ["--chdir", str(ws), "--", *inner]
        return a


def default_venv() -> Path | None:
    """The harness venv the builder gets read-only (python + pytest + the app deps)."""
    v = Path(os.environ.get("VDH_BUILDER_VENV") or REPO_ROOT / ".venv")
    return v if (v / "bin" / "python").exists() else None


def venv_binds(venv: Path) -> list[Path]:
    """Read-only paths the venv needs: itself and the base interpreter it links to (uv python dir)."""
    venv = Path(venv).absolute()
    out = [venv]
    cfg = venv / "pyvenv.cfg"
    home = None
    if cfg.is_file():
        for line in cfg.read_text().splitlines():
            if line.split("=", 1)[0].strip() == "home":
                home = Path(line.split("=", 1)[1].strip())
    py = (venv / "bin" / "python").resolve()
    for base in filter(None, [home.parent if home else None, py.parent.parent]):
        if base.exists() and base not in out and not base.resolve().is_relative_to(Path("/usr")):
            out.append(base)
    return out


def run_in_jail(jail: Jail, inner: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
    """Synchronous helper (tests, probes): run ``inner`` in the jail, return (rc, stdout, stderr)."""
    import subprocess

    p = subprocess.run(jail.argv(inner), capture_output=True, text=True, timeout=timeout_s, env={}, check=False)
    return p.returncode, p.stdout, p.stderr


# ------------------------------------------------------------------------------- claude run -------
@dataclass
class ClaudeCodeResult:
    ok: bool
    exit_code: int | None
    started_at: datetime
    latency_ms: int
    model: str
    timed_out: bool = False
    is_error: bool = False
    subtype: str | None = None
    result_text: str = ""
    num_turns: int | None = None
    total_cost_usd: Decimal | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    model_usage: dict[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    events: int = 0
    tools: list[str] = field(default_factory=list)  # tools the session actually had (init event)
    # per-API-message usage seen in assistant events (keyed by message id): the only usage we have
    # when the run is killed before its result event
    partial_usage: dict[str, dict[str, Any]] = field(default_factory=dict)
    transcript_path: Path | None = None
    error: str | None = None
    stderr_tail: str = ""


def claude_binary(name: str = "claude") -> Path:
    exe = shutil.which(name)
    if not exe:
        raise JailError(f"{name!r} not found on PATH")
    return Path(exe).resolve()


def claude_argv(
    exe: Path,
    prompt: str,
    *,
    model: str,
    max_turns: int,
    permission_mode: str = "acceptEdits",
    allowed_tools: tuple[str, ...] | list[str] = DEFAULT_ALLOWED_TOOLS,
    append_system_prompt: str | None = None,
) -> list[str]:
    a = [
        str(exe),
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        permission_mode,
        "--tools",
        ",".join(allowed_tools),
        "--allowedTools",
        ",".join(allowed_tools),
        "--disallowedTools",
        ",".join(DISALLOWED_TOOLS),
        "--strict-mcp-config",
        "--no-session-persistence",
    ]
    if append_system_prompt:
        a += ["--append-system-prompt", append_system_prompt]
    return a


def parse_result_event(ev: dict[str, Any], res: ClaudeCodeResult) -> None:
    res.subtype = ev.get("subtype")
    res.is_error = bool(ev.get("is_error"))
    res.result_text = ev.get("result") or ""
    res.num_turns = ev.get("num_turns")
    cost = ev.get("total_cost_usd")
    res.total_cost_usd = None if cost is None else money(str(cost))
    res.usage = ev.get("usage") or {}
    res.model_usage = ev.get("modelUsage") or {}
    res.session_id = ev.get("session_id") or res.session_id


async def run_claude_code(
    prompt: str,
    *,
    ws: Path,
    model: str,
    max_turns: int = 40,
    timeout_s: float = 1800.0,
    cc_home: Path | None = None,
    transcript_path: Path | None = None,
    permission_mode: str = "acceptEdits",
    allowed_tools: tuple[str, ...] | list[str] = DEFAULT_ALLOWED_TOOLS,
    append_system_prompt: str | None = None,
    ro_binds: list[Path] | None = None,
    extra_env: dict[str, str] | None = None,
    credentials_source: Path | None = None,
    venv: Path | bool | None = True,
) -> ClaudeCodeResult:
    """Run one headless Claude Code session in the jail. Never raises for a failed run: the outcome is
    in the result (ok/is_error/timed_out/error), so the caller always records the call."""
    from harness.config import get_settings

    s = get_settings()
    ws = Path(ws).resolve()
    if not ws.is_dir():
        raise JailError(f"workspace {ws} does not exist")
    cc_home = Path(cc_home or s.workdir / "builder" / "cc-home")
    prepare_cc_home(cc_home, credentials_source)
    exe = claude_binary(s.claude_code_bin)
    if transcript_path is None:
        tdir = ws.parent / "transcripts"
        tdir.mkdir(parents=True, exist_ok=True)
        transcript_path = tdir / f"{utcnow().strftime('%Y%m%dT%H%M%S%f')}.jsonl"
    transcript_path = Path(transcript_path)
    if transcript_path.resolve().is_relative_to(ws):
        raise JailError("the transcript must live outside the builder workspace")
    jail = Jail(
        ws=ws,
        cc_home=cc_home,
        ro_binds=[exe, *(ro_binds or [])],
        extra_env=dict(extra_env or {}),
        venv=default_venv() if venv is True else (venv or None),
    )
    argv = jail.argv(
        claude_argv(
            exe,
            prompt,
            model=model,
            max_turns=max_turns,
            permission_mode=permission_mode,
            allowed_tools=allowed_tools,
            append_system_prompt=append_system_prompt,
        )
    )
    res = ClaudeCodeResult(
        ok=False, exit_code=None, started_at=utcnow(), latency_ms=0, model=model, transcript_path=transcript_path
    )
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={},
        start_new_session=True,
        limit=16 * 1024 * 1024,
    )
    stderr_chunks: list[bytes] = []

    async def pump_stdout() -> None:
        assert proc.stdout is not None
        with transcript_path.open("ab") as fh:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                fh.write(line)
                fh.flush()
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                res.events += 1
                if ev.get("type") == "system" and ev.get("session_id"):
                    res.session_id = ev["session_id"]
                    if ev.get("subtype") == "init":
                        res.tools = list(ev.get("tools") or [])
                if ev.get("type") == "assistant":
                    msg = ev.get("message") or {}
                    if msg.get("id") and isinstance(msg.get("usage"), dict):
                        res.partial_usage[msg["id"]] = msg["usage"]
                if ev.get("type") == "result":
                    parse_result_event(ev, res)

    async def pump_stderr() -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(65536):
            stderr_chunks.append(chunk)
            del stderr_chunks[:-8]

    try:
        await asyncio.wait_for(asyncio.gather(pump_stdout(), pump_stderr(), proc.wait()), timeout=timeout_s)
    except TimeoutError:
        res.timed_out = True
        res.error = f"timed out after {timeout_s:.0f}s; killed"
        _kill_group(proc.pid)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=10)
    except asyncio.CancelledError:
        _kill_group(proc.pid)
        raise
    finally:
        res.latency_ms = int((time.monotonic() - t0) * 1000)
        res.exit_code = proc.returncode
        res.stderr_tail = b"".join(stderr_chunks).decode("utf-8", "replace")[-2000:]
        with contextlib.suppress(OSError):
            sync_back_credentials(cc_home, credentials_source)
    if not res.timed_out:
        if res.exit_code != 0 and res.error is None:
            res.error = f"claude exited {res.exit_code}: {res.stderr_tail.strip()[-300:]}"
        elif res.subtype is None and res.error is None:
            res.error = "no result event in the stream"
    res.ok = res.exit_code == 0 and not res.timed_out and not res.is_error and res.subtype is not None
    if res.is_error and res.error is None:
        res.error = f"result {res.subtype}: {res.result_text[:300]}"
    return res


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def to_call_result(res: ClaudeCodeResult):
    """``providers.CallResult`` for the ledger. Cost is Claude Code's ``total_cost_usd``
    (``subscription_notional``); tokens are the session totals from the result event."""
    from harness.routing.providers import CallResult

    have_usage = res.subtype is not None
    u = res.usage or {}
    if not have_usage and res.partial_usage:
        # killed before the result event: tokens from the streamed messages, cost unknown (ok=False)
        u = {
            k: sum(int(m.get(k) or 0) for m in res.partial_usage.values())
            for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        }
        have_usage = True
    return CallResult(
        provider="claude_code_cli",
        model=res.model,
        base_url_kind="claude_code_cli",
        started_at=res.started_at,
        latency_ms=res.latency_ms,
        # the call is "ok" for the ledger whenever Claude Code reported its cost (even error_max_turns);
        # the stage outcome carries success. No reported cost → ok=False → cost_basis "unknown".
        ok=res.total_cost_usd is not None,
        text=res.result_text,
        tokens_in=u.get("input_tokens") if have_usage else None,
        tokens_out=u.get("output_tokens") if have_usage else None,
        cache_read=u.get("cache_read_input_tokens", 0) if have_usage else None,
        cache_write=u.get("cache_creation_input_tokens", 0) if have_usage else None,
        reported_cost_usd=res.total_cost_usd,
        request_id=res.session_id,
        error=res.error,
        raw={
            "num_turns": res.num_turns,
            "subtype": res.subtype,
            "modelUsage": res.model_usage,
            "timed_out": res.timed_out,
            "transcript": str(res.transcript_path) if res.transcript_path else None,
        },
    )


async def run_claude(
    workspace: Path,
    prompt: str,
    *,
    model: str,
    max_turns: int,
    timeout_s: float,
    purpose: str,
    stage_ctx: Any = None,
    transcript_path: Path | None = None,
    append_system_prompt: str | None = None,
) -> dict[str, Any]:
    """Orchestrator entry point: one jailed Claude Code session in ``workspace``.

    The builder can read/edit/create files and run Bash (``python -m pytest -q`` resolves to the harness
    venv, bound read-only) without prompts. If ``stage_ctx`` (a ``harness.ledger.stages.StageRunCtx``)
    is given, the call is recorded on it (one ``model_calls`` row, ``subscription_notional``) and the
    transcript is added to its artifacts. ``purpose`` is a short label used in the transcript name.

    Returns ``{ok, cost_usd, cost_basis, tokens_in, tokens_out, cache_read, cache_write, num_turns,
    duration_ms, transcript_path, result_text, error, subtype, timed_out, session_id, call_id}``.
    """
    ws = Path(workspace).resolve()
    if transcript_path is None:
        tdir = ws.parent / "transcripts"
        tdir.mkdir(parents=True, exist_ok=True)
        sid = getattr(stage_ctx, "stage_run_id", None) or utcnow().strftime("%Y%m%dT%H%M%S%f")
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in purpose)[:40] or "run"
        transcript_path = tdir / f"{sid}-{safe}.jsonl"
    res = await run_claude_code(
        prompt,
        ws=ws,
        model=model,
        max_turns=max_turns,
        timeout_s=timeout_s,
        transcript_path=transcript_path,
        append_system_prompt=append_system_prompt,
    )
    cr = to_call_result(res)
    call_id = None
    cost_basis = "subscription_notional" if res.total_cost_usd is not None else "unknown"
    if stage_ctx is not None:
        mc = stage_ctx.record(cr)
        call_id, cost_basis = mc.call_id, mc.cost_basis
        stage_ctx.artifacts.append(str(transcript_path))
    return {
        "ok": res.ok,
        "cost_usd": res.total_cost_usd,
        "cost_basis": cost_basis,
        "tokens_in": cr.tokens_in,
        "tokens_out": cr.tokens_out,
        "cache_read": cr.cache_read,
        "cache_write": cr.cache_write,
        "num_turns": res.num_turns,
        "duration_ms": res.latency_ms,
        "transcript_path": str(transcript_path),
        "result_text": res.result_text,
        "error": res.error,
        "subtype": res.subtype,
        "timed_out": res.timed_out,
        "session_id": res.session_id,
        "call_id": call_id,
    }
