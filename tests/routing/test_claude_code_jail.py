"""Builder jail (PLAN.md D6.2). Cheap shell probes through bwrap; no model calls."""

import json
import os
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from harness.routing.adapters import claude_code as cc
from harness.routing.adapters.claude_code import Jail, JailError, run_in_jail

pytestmark = pytest.mark.skipif(not Path(cc.BWRAP).exists(), reason="bubblewrap not installed")


@pytest.fixture
def layout(tmp_path):
    """$WORKDIR layout: products/<id>/ws next to examiner/<id>/ and harness.db, like ~/.vdh/work."""
    wd = tmp_path / ".vdh" / "work"
    ws = wd / "products" / "p1" / "ws"
    ws.mkdir(parents=True)
    ex = wd / "examiner" / "p1"
    ex.mkdir(parents=True)
    (ex / "C-R1-001.json").write_text('{"canary":"VDH-CANARY-TEST"}')
    (wd / "harness.db").write_text("db")
    (wd / "secrets").mkdir()
    (wd / "secrets" / "fernet.key").write_text("k")
    return wd, ws


def sh(jail, cmd):
    return run_in_jail(jail, ["/bin/sh", "-c", cmd])


def test_examiner_checks_unreadable_inside_jail(layout):
    wd, ws = layout
    jail = Jail(ws=ws)
    rc, out, _err = sh(jail, f"cat {wd}/examiner/p1/C-R1-001.json")
    assert rc != 0 and "VDH-CANARY" not in out
    for p in (wd / "harness.db", wd / "secrets" / "fernet.key", wd / "examiner"):
        rc, out, _ = sh(jail, f"test -e {p} && echo VISIBLE || echo hidden")
        assert out.strip() == "hidden", p
    # only the workspace exists under the workdir
    rc, out, _ = sh(jail, f"ls -A {wd}; ls -A {wd}/products")
    assert out.split() == ["products", "p1"]


def test_real_vdh_dirs_and_repo_not_mounted(layout):
    _, ws = layout
    jail = Jail(ws=ws, venv=cc.default_venv())
    home = Path.home()
    repo = Path(__file__).resolve().parents[2]
    for p in (
        home / ".vdh" / "work" / "examiner",
        home / ".vdh" / "work" / "harness.db",
        home / ".claude",
        repo / ".env",
        repo / "harness",
        repo / "ledger",
    ):
        _rc, out, _ = sh(jail, f"test -e {p} && echo VISIBLE || echo hidden")
        assert out.strip() == "hidden", p


def test_env_is_scrubbed_and_workspace_writable(layout, monkeypatch):
    _, ws = layout
    monkeypatch.setenv("GH_APP_PRIVATE_KEY_PATH", "/secret")
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "sk-secret")
    rc, out, _ = sh(Jail(ws=ws), "env; echo hi > made.txt; pwd")
    assert rc == 0
    assert "GH_APP" not in out and "SIMHOURS" not in out and "sk-secret" not in out
    assert (ws / "made.txt").read_text() == "hi\n"
    assert out.strip().splitlines()[-1] == str(ws)
    with pytest.raises(JailError):
        Jail(ws=ws, extra_env={"GITHUB_TOKEN": "x"}).env()


def test_venv_python_and_pytest_available(layout):
    _, ws = layout
    venv = cc.default_venv()
    if venv is None:
        pytest.skip("no harness .venv")
    (ws / "test_ok.py").write_text("import pydantic, httpx, starlette, uvicorn\n\ndef test_ok():\n    assert True\n")
    rc, out, err = sh(Jail(ws=ws, venv=venv), "python -m pytest -q -p no:cacheprovider 2>&1 | tail -1")
    assert rc == 0 and "1 passed" in out, out + err


def test_argv_flags():
    a = cc.claude_argv(Path("/x/claude"), "do it", model="sonnet", max_turns=7)
    s = " ".join(a)
    for f in (
        "-p",
        "--output-format stream-json",
        "--verbose",
        "--model sonnet",
        "--max-turns 7",
        "--permission-mode acceptEdits",
        "--disallowedTools WebFetch,WebSearch",
        "--tools Read,Edit",
    ):
        assert f in s


FAKE_CLAUDE = r"""#!/bin/sh
# fake claude: proves what the jailed process can see, then emits a stream-json session
leak=$(cat "$VDH_TEST_SECRET" 2>/dev/null || echo none)
cred=$(test -r "$CLAUDE_CONFIG_DIR/.credentials.json" && echo yes || echo no)
echo '{"type":"system","subtype":"init","session_id":"s-1","tools":["Read","Bash"]}'
echo '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":3,"output_tokens":4}}}'
echo "made" > hello.txt
if [ "$FAKE_MODE" = "hang" ]; then sleep 30; fi
R1='{"type":"result","subtype":"success","is_error":false,"result":"leak=%s cred=%s","num_turns":2,'
R2='"total_cost_usd":0.0123456,"usage":{"input_tokens":10,"output_tokens":20,"cache_read_input_tokens":30,'
R3='"cache_creation_input_tokens":40},"modelUsage":{},"session_id":"s-1"}'
printf "$R1$R2$R3\n" "$leak" "$cred"
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch, layout):
    from harness.config import get_settings

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text(FAKE_CLAUDE)
    exe.chmod(0o755)
    src = tmp_path / "user-claude"
    src.mkdir()
    (src / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"expiresAt": 1000, "accessToken": "t"}}))
    wd, ws = layout
    monkeypatch.setenv("CLAUDE_CODE_BIN", str(exe))
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(wd))
    monkeypatch.setenv("VDH_CLAUDE_SOURCE_CONFIG_DIR", str(src))
    get_settings.cache_clear()
    yield exe, src, wd, ws
    get_settings.cache_clear()


async def test_run_claude_code_parses_result_and_jails(fake_claude):
    _exe, _src, wd, ws = fake_claude
    res = await cc.run_claude_code("hi", ws=ws, model="haiku", max_turns=3, timeout_s=30)
    assert res.ok, res.error
    assert res.total_cost_usd == Decimal("0.012346") and res.num_turns == 2 and res.tools == ["Read", "Bash"]
    assert "cred=yes" in res.result_text  # the login copy is readable inside
    assert (ws / "hello.txt").read_text() == "made\n"
    assert res.transcript_path and not res.transcript_path.resolve().is_relative_to(ws)
    cred = wd / "builder" / "cc-home" / ".credentials.json"
    assert cred.stat().st_mode & 0o777 == 0o600
    call = cc.to_call_result(res)
    assert (call.tokens_in, call.tokens_out, call.cache_read, call.cache_write) == (10, 20, 30, 40)
    assert call.base_url_kind == "claude_code_cli" and call.ok


async def test_run_claude_records_on_stage_and_secret_hidden(fake_claude, tmp_path, monkeypatch):
    from harness.ledger.stages import stage_run, verify_ledger

    _exe, _src, wd, ws = fake_claude
    monkeypatch.setenv("VDH_TEST_SECRET", str(wd / "examiner" / "p1" / "C-R1-001.json"))
    led = tmp_path / "ledger"
    async with stage_run("implement", harness_run_id="hr", product_id="p1", ledger=led) as sr:
        out = await cc.run_claude(
            ws, "build", model="sonnet", max_turns=5, timeout_s=30, purpose="implement", stage_ctx=sr
        )
    assert out["ok"] and out["cost_usd"] == Decimal("0.012346") and out["cost_basis"] == "subscription_notional"
    assert out["tokens_in"] == 10 and out["num_turns"] == 2 and out["call_id"]
    assert sr.row["cost_usd"] == "0.012346" and sr.row["model_calls"] == 1
    assert out["transcript_path"] in sr.row["artifacts"]
    assert verify_ledger(led).ok
    # the result text reports what `cat $VDH_TEST_SECRET` saw: env was cleared, so nothing
    assert "leak=none" in out["result_text"]


async def test_timeout_kills_and_cost_unknown(fake_claude, monkeypatch):
    exe, _src, _wd, ws = fake_claude
    exe.write_text(FAKE_CLAUDE.replace('if [ "$FAKE_MODE" = "hang" ]', "if true"))
    res = await cc.run_claude_code("hi", ws=ws, model="haiku", max_turns=3, timeout_s=1.5)
    assert res.timed_out and not res.ok and res.total_cost_usd is None
    call = cc.to_call_result(res)
    assert not call.ok and call.tokens_in == 3  # partial usage from streamed messages
    from harness.routing.prices import load_prices
    from harness.routing.providers import to_model_call

    mc = to_model_call(call, load_prices(), scope="build", harness="claude_code", stage_run_id="sr_x")
    assert mc.cost_basis == "unknown" and mc.cost_usd is None


def test_credentials_newest_wins(tmp_path):
    src, home = tmp_path / "src", tmp_path / "cc"
    src.mkdir()
    (src / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"expiresAt": 5}}))
    cc.prepare_cc_home(home, src)
    assert json.loads((home / ".credentials.json").read_text())["claudeAiOauth"]["expiresAt"] == 5
    assert json.loads((home / ".claude.json").read_text())["hasCompletedOnboarding"] is True
    # refreshed inside the jail → written back
    (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"expiresAt": 9}}))
    assert cc.sync_back_credentials(home, src)
    assert json.loads((src / ".credentials.json").read_text())["claudeAiOauth"]["expiresAt"] == 9
    assert (src / ".credentials.json").stat().st_mode & 0o777 == 0o600
    assert not cc.sync_back_credentials(home, src)
    shutil.rmtree(home)
    os.remove(src / ".credentials.json")
    with pytest.raises(JailError, match="login"):
        cc.prepare_cc_home(home, src)
