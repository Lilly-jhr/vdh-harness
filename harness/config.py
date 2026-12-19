"""Harness settings (PLAN.md P0.2).

All configuration comes from the environment (and an optional, git-ignored `.env`). Two profiles:

* ``local``   – Wed/Fri runs on a developer machine behind a Cloudflare tunnel; GitHub App identity;
                Claude Code subscription + free tiers + the order's ``model_gateway``.
* ``sandbox`` – Final 2: the container Sim Hours runs; everything through ``SIMHOURS_*``.

The profile is ``VDH_PROFILE`` if set, otherwise ``sandbox`` when both ``SIMHOURS_WORKDIR`` and
``SIMHOURS_GIT_REMOTE`` are present, otherwise ``local``.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Profile = Literal["local", "sandbox"]

FRIDAY_CUTOFF_DEFAULT = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)

# GitHub naming rules: owners are 1-39 alphanumerics or single inner hyphens; repos are [A-Za-z0-9._-]{1,100},
# excluding "." and "..".
_GH_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}"
_GH_REPO = r"(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}"
CHECKS_REPO_RE = re.compile(rf"^(?:(?P<owner>{_GH_OWNER})/)?(?P<repo>{_GH_REPO})$")


def _default_profile() -> Profile:
    explicit = os.environ.get("VDH_PROFILE")
    if explicit in ("local", "sandbox"):
        return explicit  # type: ignore[return-value]
    if os.environ.get("SIMHOURS_WORKDIR") and os.environ.get("SIMHOURS_GIT_REMOTE"):
        return "sandbox"
    return "local"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False)

    vdh_profile: Profile = Field(default_factory=_default_profile)
    port: int = 8080
    host: str = "0.0.0.0"  # noqa: S104 - the front door must be reachable (tunnel / sandbox $PORT)
    harness_repo_url: str = ""

    # --- front door: relay (recommended) or HTTPS with Standard Webhooks ------------------------
    simhours_relay_key: SecretStr | None = None  # "swrelay.v1.…", shown once at endpoint registration
    simhours_relay_url: str = "https://simhours.10academy.org/api/mcp/relay"
    # Relay polling. The relay does not return a long-poll early when an item arrives, and every call on
    # one relay key slows down while other calls on that key are open (measured 2026-12-16: 0.6–1.2 s per
    # call idle, 2.8–6.4 s with 4 open 2 s polls). A health check has 5 s from sent to reply, so: few
    # workers, short polls (wait 0) with a small idle gap, ≈ 2 × 40 polls/min (limit 600).
    simhours_relay_wait_s: float = 0.0
    simhours_relay_workers: int = 2
    simhours_relay_idle_gap_s: float = 0.5
    simhours_signing_secret: SecretStr | None = None  # "whsec_<base64>" (HTTPS transport; contract name)
    simhours_webhook_secret: SecretStr | None = None  # older name for the same secret
    public_url: str | None = None  # HTTPS transport only: our public base URL, for release.webhook_url
    sig_tolerance_s: int = 300

    # --- Sim Hours sandbox contract (Final 2) ----------------------------------------------------
    simhours_workdir: Path = Field(default_factory=lambda: Path.home() / ".vdh" / "work")
    simhours_git_remote: str | None = None
    simhours_budget_usd: Decimal | None = None
    simhours_model_openai_base_url: str | None = None
    simhours_model_anthropic_base_url: str | None = None
    simhours_model_api_key: SecretStr | None = None

    # --- GitHub Apps (local profile) -------------------------------------------------------------
    gh_org: str | None = None
    gh_app_id: str | None = None
    gh_app_slug: str | None = None
    gh_app_private_key_path: Path | None = None
    gh_examiner_app_id: str | None = None
    gh_examiner_app_slug: str | None = None
    gh_examiner_private_key_path: Path | None = None
    # "<repo>" (owner defaults to GH_ORG) or "<owner>/<repo>". The owner may differ from GH_ORG, so the
    # checks repo can sit outside the harness app's installation (holdout isolation, PLAN.md D6.1).
    gh_checks_repo: str = "vdh-checks"

    # --- free-tier, OpenAI-compatible endpoint (local profile; non-Claude models only) -----------
    free_tier_base_url: str | None = None
    dashscope_base_url: str | None = None
    dashscope_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    dashscope_model: str | None = None
    free_tier_api_key: SecretStr | None = None

    # --- Claude Code CLI (local profile builder) -------------------------------------------------
    claude_code_bin: str = "claude"

    # --- guards ----------------------------------------------------------------------------------
    friday_cutoff: datetime = FRIDAY_CUTOFF_DEFAULT

    @field_validator("gh_checks_repo")
    @classmethod
    def _checks_repo_format(cls, v: str) -> str:
        v = v.strip()
        if not CHECKS_REPO_RE.match(v):
            raise ValueError(
                f"GH_CHECKS_REPO={v!r} is not '<repo>' or '<owner>/<repo>' "
                "(e.g. 'vdh-checks' or 'Lilly-jhr/vdh-checks'); URLs, extra path segments and spaces are not allowed"
            )
        return v

    @model_validator(mode="after")
    def _normalise(self) -> Settings:
        self.simhours_workdir = self.simhours_workdir.expanduser()
        for attr in ("gh_app_private_key_path", "gh_examiner_private_key_path"):
            p = getattr(self, attr)
            if p is not None:
                setattr(self, attr, p.expanduser())
        if self.friday_cutoff.tzinfo is None:
            raise ValueError("FRIDAY_CUTOFF must carry a timezone (use ...Z)")
        return self

    # ---------------------------------------------------------------- derived values / checks ---
    def webhook_key(self) -> bytes:
        """Raw HMAC key: base64-decode of the part after ``whsec_``."""
        secret = self.simhours_signing_secret or self.simhours_webhook_secret
        if secret is None:
            raise ValueError("SIMHOURS_SIGNING_SECRET is not set")
        return decode_whsec(secret.get_secret_value())

    def transport(self) -> Literal["relay", "https"]:
        return "relay" if self.simhours_relay_key else "https"

    def checks_repo_ref(self) -> tuple[str, str]:
        """``(owner, repo)`` of the holdout checks repo. A bare name is owned by ``GH_ORG``."""
        m = CHECKS_REPO_RE.match(self.gh_checks_repo)
        assert m is not None  # enforced by the field validator
        owner = m.group("owner") or self.gh_org
        if not owner:
            raise ValueError(f"GH_CHECKS_REPO={self.gh_checks_repo!r} has no owner and GH_ORG is not set")
        return owner, m.group("repo")

    @property
    def workdir(self) -> Path:
        return self.simhours_workdir

    def problems_for(self, purpose: Literal["serve", "github", "sandbox"]) -> list[str]:
        """Human-readable list of missing/invalid settings for a purpose (empty = OK)."""
        out: list[str] = []
        if purpose == "serve" and self.transport() == "https":
            try:
                self.webhook_key()
            except ValueError as e:
                out.append(f"{e} (or set SIMHOURS_RELAY_KEY to use the relay transport)")
        if purpose == "github":
            for name in ("gh_org", "gh_app_id", "gh_app_private_key_path"):
                if not getattr(self, name):
                    out.append(f"{name.upper()} is not set")
            p = self.gh_app_private_key_path
            if p is not None and not p.is_file():
                out.append(f"GH_APP_PRIVATE_KEY_PATH does not exist: {p}")
            try:
                self.checks_repo_ref()
            except ValueError as e:
                out.append(str(e))
            ep = self.gh_examiner_private_key_path
            if ep is not None and not ep.is_file():
                out.append(f"GH_EXAMINER_PRIVATE_KEY_PATH does not exist: {ep}")
        if purpose == "sandbox" or self.vdh_profile == "sandbox":
            for name in (
                "simhours_git_remote",
                "simhours_budget_usd",
                "simhours_model_api_key",
            ):
                if getattr(self, name) in (None, ""):
                    out.append(f"{name.upper()} is not set")
            if not (self.simhours_model_openai_base_url or self.simhours_model_anthropic_base_url):
                out.append("neither SIMHOURS_MODEL_OPENAI_BASE_URL nor SIMHOURS_MODEL_ANTHROPIC_BASE_URL is set")
        return out

    def redacted(self) -> dict[str, object]:
        """Settings as a dict safe to log (secrets masked)."""
        d = self.model_dump()
        for k, v in list(d.items()):
            if isinstance(getattr(self, k), SecretStr):
                d[k] = "***" if v is not None else None
        if self.simhours_git_remote:
            d["simhours_git_remote"] = _redact_url(self.simhours_git_remote)
        return {k: (str(v) if isinstance(v, Path | Decimal | datetime) else v) for k, v in d.items()}


def decode_whsec(raw: str) -> bytes:
    raw = raw.strip()
    if not raw.startswith("whsec_"):
        raise ValueError("signing secret must start with 'whsec_'")
    try:
        return base64.b64decode(raw.removeprefix("whsec_"), validate=True)
    except binascii.Error as e:
        raise ValueError(f"signing secret is not valid base64 after 'whsec_': {e}") from e


def _redact_url(url: str) -> str:
    """Hide credentials embedded in a URL (https://user:token@host/...)."""
    if "://" in url and "@" in url.split("://", 1)[1].split("/", 1)[0]:
        scheme, rest = url.split("://", 1)
        return f"{scheme}://***@{rest.split('@', 1)[1]}"
    return url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
