"""Model provider clients (PLAN.md D5, P0.6).

* Claude models over an Anthropic-compatible endpoint (Sim Hours ``SIMHOURS_MODEL_ANTHROPIC_BASE_URL``
  or an order's gateway): the official ``anthropic`` SDK with ``base_url``.
* Non-Claude models over OpenAI-compatible endpoints (free tiers, ``SIMHOURS_MODEL_OPENAI_BASE_URL``):
  the official ``openai`` SDK.
* Claude Code CLI (local builder): subprocess. ``claude -p --output-format json`` reports usage and
  ``total_cost_usd``.

Every call returns a ``CallResult`` with exact usage as the provider reported it. ``to_model_call``
turns it into a ledger row with the right ``cost_basis``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from harness.config import Settings
from harness.jsonutil import money, new_id, utcnow
from harness.ledger.models import CostBasis, ModelCall
from harness.routing.config import RoutingConfig
from harness.routing.prices import PriceTable, cost_for


@dataclass
class CallResult:
    provider: str
    model: str
    base_url_kind: str
    started_at: datetime
    latency_ms: int
    ok: bool
    text: str = ""
    tokens_in: int | None = None
    tokens_out: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    reported_cost_usd: Decimal | None = None  # gateway- or CLI-reported
    request_id: str | None = None
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class ProviderError(RuntimeError):
    pass


def _cred(settings: Settings, env_name: str | None) -> str | None:
    if not env_name:
        return None
    v = getattr(settings, env_name.lower(), None)
    if v is None:
        v = os.environ.get(env_name)
    if hasattr(v, "get_secret_value"):
        v = v.get_secret_value()
    return v or None


class Providers:
    def __init__(self, settings: Settings, routing: RoutingConfig, prices: PriceTable):
        self.s, self.routing, self.prices = settings, routing, prices

    # -------------------------------------------------------------- endpoint resolution --------
    def endpoint(self, provider: str) -> tuple[str, str | None, str | None]:
        """(base_url_kind, base_url, api_key) for a provider name from routing.yaml."""
        p = self.routing.providers[provider]
        return p["base_url_kind"], _cred(self.s, p.get("base_url_env")), _cred(self.s, p.get("key_env"))

    def sdk_kind(self, provider: str, model: str) -> str:
        kind = self.routing.providers[provider]["base_url_kind"]
        if kind == "claude_code_cli":
            return "cli"
        if kind in ("simhours_anthropic", "anthropic"):
            return "anthropic"
        if kind == "order_gateway":
            return "anthropic" if model.startswith("claude") else "openai"
        return "openai"

    # -------------------------------------------------------------- calls ----------------------
    def complete(
        self,
        provider: str,
        model: str,
        prompt: str,
        *,
        max_tokens: int = 256,
        timeout_s: float = 60.0,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> CallResult:
        kind, env_url, env_key = self.endpoint(provider)
        base_url, api_key = base_url or env_url, api_key or env_key
        sdk = self.sdk_kind(provider, model)
        started, t0 = utcnow(), time.monotonic()
        try:
            if sdk == "cli":
                r = self._claude_cli(model, prompt, timeout_s)
            elif sdk == "anthropic":
                r = self._anthropic(base_url, api_key, model, prompt, max_tokens, timeout_s)
            else:
                r = self._openai(base_url, api_key, model, prompt, max_tokens, timeout_s)
            ok, err = True, None
        except Exception as e:  # recorded, never swallowed silently
            r, ok, err = {}, False, f"{type(e).__name__}: {e}"[:500]
        return CallResult(
            provider=provider,
            model=model,
            base_url_kind=kind,
            started_at=started,
            latency_ms=int((time.monotonic() - t0) * 1000),
            ok=ok,
            error=err,
            **r,
        )

    def list_models(self, provider: str) -> list[str]:
        _, base_url, api_key = self.endpoint(provider)
        sdk = self.sdk_kind(provider, "")
        if sdk == "cli":
            return ["sonnet", "opus", "haiku"]  # Claude Code CLI aliases
        if not base_url or not api_key:
            raise ProviderError(f"{provider}: base URL or key not configured")
        if sdk == "anthropic":
            import anthropic

            c = anthropic.Anthropic(base_url=base_url, api_key=api_key, timeout=20.0)
            return [m.id for m in c.models.list()]
        import openai

        c = openai.OpenAI(base_url=base_url, api_key=api_key, timeout=20.0)
        return [m.id for m in c.models.list()]

    # -------------------------------------------------------------- SDK adapters ---------------
    @staticmethod
    def _anthropic(base_url, api_key, model, prompt, max_tokens, timeout_s) -> dict[str, Any]:
        import anthropic

        if not api_key:
            raise ProviderError("no API key for Anthropic-compatible endpoint")
        client = anthropic.Anthropic(base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=2)
        resp = client.messages.create(
            model=model, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}]
        )
        u = resp.usage
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return {
            "text": text,
            "tokens_in": u.input_tokens,
            "tokens_out": u.output_tokens,
            "cache_read": u.cache_read_input_tokens or 0,
            "cache_write": u.cache_creation_input_tokens or 0,
            "request_id": getattr(resp, "_request_id", None),
            "raw": {"stop_reason": resp.stop_reason},
        }

    @staticmethod
    def _openai(base_url, api_key, model, prompt, max_tokens, timeout_s) -> dict[str, Any]:
        import openai

        if not base_url or not api_key:
            raise ProviderError("OpenAI-compatible endpoint: base URL or key not configured")
        client = openai.OpenAI(base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=2)
        resp = client.chat.completions.create(
            model=model, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}]
        )
        u = resp.usage
        cached = 0
        if u is not None and u.prompt_tokens_details is not None:
            cached = u.prompt_tokens_details.cached_tokens or 0
        extra = (u.model_extra or {}) if u is not None else {}
        reported = extra.get("cost")  # e.g. OpenRouter returns the charged cost in usage.cost
        return {
            "text": resp.choices[0].message.content or "" if resp.choices else "",
            "tokens_in": None if u is None else u.prompt_tokens - cached,
            "tokens_out": None if u is None else u.completion_tokens,
            "cache_read": cached,
            "cache_write": 0,
            "reported_cost_usd": None if reported is None else money(str(reported)),
            "request_id": getattr(resp, "id", None),
        }

    def _claude_cli(self, model: str, prompt: str, timeout_s: float) -> dict[str, Any]:
        exe = shutil.which(self.s.claude_code_bin)
        if not exe:
            raise ProviderError("claude CLI not found")
        proc = subprocess.run(
            [exe, "-p", prompt, "--output-format", "json", "--model", model, "--max-turns", "1"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            raise ProviderError(f"claude exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        out = json.loads(proc.stdout)
        u = out.get("usage") or {}
        cost = out.get("total_cost_usd")
        return {
            "text": out.get("result", ""),
            "tokens_in": u.get("input_tokens"),
            "tokens_out": u.get("output_tokens"),
            "cache_read": u.get("cache_read_input_tokens", 0),
            "cache_write": u.get("cache_creation_input_tokens", 0),
            "reported_cost_usd": None if cost is None else money(str(cost)),
            "request_id": out.get("session_id"),
            "raw": {"num_turns": out.get("num_turns"), "modelUsage": out.get("modelUsage")},
        }


FREE_PROVIDERS = frozenset({"free_tier", "free_openai_compat"})


def free_providers() -> frozenset[str]:
    """Providers whose calls cost $0 by construction. Any other OpenAI-compatible endpoint (DashScope, an
    order's gateway) is priced from the table, or recorded as unknown: never assumed free.
    VDH_FREE_PROVIDERS adds names (comma-separated), e.g. while on a provider's free quota."""
    extra = {x.strip() for x in os.environ.get("VDH_FREE_PROVIDERS", "").split(",") if x.strip()}
    return FREE_PROVIDERS | extra


def cost_basis_for(result: CallResult, prices: PriceTable) -> tuple[Decimal | None, CostBasis, str | None]:
    """Decide ``(cost_usd, cost_basis, price_ref)`` for one call. Order: reported > free > table > unknown."""
    if result.base_url_kind == "claude_code_cli":
        if result.reported_cost_usd is not None:
            return result.reported_cost_usd, "subscription_notional", None
        return None, "unknown", None
    if result.base_url_kind == "openai_compat" and result.provider in free_providers():
        return Decimal(0), "free_tier", None  # a free-tier endpoint by configuration
    if result.reported_cost_usd is not None:
        return result.reported_cost_usd, "gateway_reported", None
    provider_for_price = "anthropic" if result.model.startswith("claude") else result.provider
    cost, ref = cost_for(
        prices,
        provider_for_price,
        result.model,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        cache_read=result.cache_read,
        cache_write=result.cache_write,
    )
    if cost is None:
        return None, "unknown", None
    return cost, "price_table", ref


def to_model_call(
    result: CallResult,
    prices: PriceTable,
    *,
    scope: str,
    harness: str,
    stage_run_id: str | None = None,
    delivery_request_id: str | None = None,
    product_id: str | None = None,
    product_version: str | None = None,
) -> ModelCall:
    cost, basis, ref = cost_basis_for(result, prices) if result.ok else (None, "unknown", None)
    if not result.ok and result.tokens_in is None:
        # a failed call with no usage: nothing was (knowably) billed
        cost, basis, ref = Decimal(0), "none", None
    return ModelCall(
        call_id=new_id("mc"),
        scope=scope,
        stage_run_id=stage_run_id,  # type: ignore[arg-type]
        delivery_request_id=delivery_request_id,
        product_id=product_id,
        product_version=product_version,
        harness=harness,
        provider=result.provider,
        model=result.model,
        base_url_kind=result.base_url_kind,  # type: ignore[arg-type]
        started_at=result.started_at,
        latency_ms=result.latency_ms,
        ok=result.ok,
        error=result.error,
        request_id=result.request_id,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        tokens_cache_read=result.cache_read,
        tokens_cache_write=result.cache_write,
        cost_usd=cost,
        cost_basis=basis,
        price_ref=ref,
    )
