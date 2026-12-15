import base64
from decimal import Decimal
from pathlib import Path

import pytest

from harness.__main__ import main
from harness.config import Settings
from harness.ledger.budget import BudgetGuard, Verdict
from harness.routing.config import load_routing
from harness.routing.prices import cost_for, load_prices
from harness.schemas import check_drift

REPO = Path(__file__).resolve().parents[1]
SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


# ------------------------------------------------------------------ config ----------------------
def test_profile_autodetect(monkeypatch, tmp_path):
    monkeypatch.delenv("VDH_PROFILE", raising=False)
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://u:tok@git.example/x.git")
    s = Settings(_env_file=None)
    assert s.vdh_profile == "sandbox"
    assert s.redacted()["simhours_git_remote"] == "https://***@git.example/x.git"
    monkeypatch.delenv("SIMHOURS_GIT_REMOTE")
    assert Settings(_env_file=None).vdh_profile == "local"


def test_webhook_secret_decoding(monkeypatch):
    monkeypatch.setenv("SIMHOURS_WEBHOOK_SECRET", SECRET)
    assert Settings(_env_file=None).webhook_key() == b"0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("SIMHOURS_WEBHOOK_SECRET", "not-prefixed")
    with pytest.raises(ValueError, match="whsec_"):
        Settings(_env_file=None).webhook_key()
    monkeypatch.setenv("SIMHOURS_WEBHOOK_SECRET", "whsec_!!!notbase64")
    with pytest.raises(ValueError, match="base64"):
        Settings(_env_file=None).webhook_key()


def test_sandbox_problems_listed(monkeypatch, tmp_path):
    monkeypatch.setenv("VDH_PROFILE", "sandbox")
    monkeypatch.setenv("SIMHOURS_WEBHOOK_SECRET", SECRET)
    probs = Settings(_env_file=None).problems_for("sandbox")
    assert any("SIMHOURS_GIT_REMOTE" in p for p in probs)
    assert any("SIMHOURS_BUDGET_USD" in p for p in probs)


# ------------------------------------------------------------------ budget ----------------------
def test_budget_envelopes_and_kill(tmp_path):
    g = BudgetGuard(total_usd=Decimal("10"), kill_file=tmp_path / "KILL")
    assert g.limit("build") == Decimal("5.500000")
    assert g.check("build", "1") is Verdict.ALLOW
    g.record("build", Decimal("4.5"))
    assert g.check("build", "0.1") is Verdict.DEGRADE  # > 80% of envelope
    assert g.check("build", "2") is Verdict.DENY
    # runtime is ring-fenced: build exhaustion does not touch it
    assert g.check("runtime", "1") is Verdict.ALLOW
    (tmp_path / "KILL").touch()
    assert g.killed and g.check("change", "0.01") is Verdict.DENY
    assert g.check("runtime", "0.01") is Verdict.ALLOW  # deliveries keep working under kill


def test_budget_runtime_borrows_reserve_then_denies():
    g = BudgetGuard(total_usd=Decimal("10"))
    g.record("runtime", Decimal("2.5"))  # runtime envelope full
    assert g.check("runtime", "0.4") is Verdict.DEGRADE  # reserve covers it
    g.record("runtime", Decimal("0.4"))
    assert g.spent["reserve"] == Decimal("0.400000")
    assert g.check("runtime", "0.2") is Verdict.DENY


def test_budget_unlimited_records_only():
    g = BudgetGuard(total_usd=None)
    g.record("build", Decimal("99"))
    assert g.check("build", "1000") is Verdict.ALLOW and not g.killed


# ------------------------------------------------------------------ prices / routing -------------
def test_cost_for_never_guesses():
    t = load_prices()
    cost, ref = cost_for(t, "anthropic", "claude-sonnet-5-5", tokens_in=1_000_000, tokens_out=100_000)
    assert cost == Decimal("3.000000") and ref.startswith("prices.yaml@")
    assert cost_for(t, "anthropic", "claude-sonnet-5-5", tokens_in=10, tokens_out=1, cache_write=5) == (None, None)
    assert cost_for(t, "nobody", "nothing", tokens_in=1, tokens_out=1) == (None, None)
    assert cost_for(t, "anthropic", "claude-haiku-5-5", tokens_in=None, tokens_out=1) == (None, None)


def test_routing_loads_and_enforces_family_split():
    r = load_routing()
    assert r.route("local", "implement.change").model == "sonnet"
    assert r.route("sandbox", "implement").harness == "native"
    # examine model ids are pinned in P0.6; until then the family check must flag them
    assert any("examine" in p for p in r.problems("sandbox"))


# ------------------------------------------------------------------ schemas / CLI ---------------
def test_committed_schemas_match_models():
    assert check_drift(REPO / "schemas") == []


def test_cli_help_and_planned_commands(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--help"])
    assert e.value.code == 0
    assert main(["serve"]) == 2
    assert "Phase 1" in capsys.readouterr().err
