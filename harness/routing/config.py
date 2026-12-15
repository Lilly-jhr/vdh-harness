"""Load and validate ``config/routing.yaml`` (PLAN.md D5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from harness.jsonutil import sha256_hex

ROUTING_FILE = Path(__file__).resolve().parents[2] / "config" / "routing.yaml"


@dataclass(frozen=True)
class Route:
    key: str
    harness: str
    provider: str
    model: str
    extra: dict[str, Any] = field(default_factory=dict)
    fallback: Route | None = None


@dataclass(frozen=True)
class RoutingConfig:
    version: int
    sha: str
    harnesses: dict[str, dict[str, Any]]
    providers: dict[str, dict[str, Any]]
    profiles: dict[str, dict[str, Route]]
    family_must_differ: list[tuple[str, str]]

    def route(self, profile: str, key: str) -> Route:
        prof = self.profiles[profile]
        if key in prof:
            return prof[key]
        base = key.split(".", 1)[0]  # 'implement.change' falls back to 'implement'
        if base in prof:
            return prof[base]
        raise KeyError(f"no route for {key!r} in profile {profile!r}")

    def family(self, route: Route) -> str:
        if route.provider == "claude_code_cli":
            return "claude"
        fam = self.providers.get(route.provider, {}).get("family", "unknown")
        if fam == "any":  # gateway: infer from the model id
            return "claude" if route.model.startswith("claude") else ("unknown" if not route.model else "non-claude")
        return fam

    def problems(self, profile: str) -> list[str]:
        out = []
        prof = self.profiles.get(profile)
        if prof is None:
            return [f"profile {profile!r} not defined"]
        for key, r in prof.items():
            if r.harness not in self.harnesses:
                out.append(f"{key}: unknown harness {r.harness!r}")
            if r.provider not in self.providers:
                out.append(f"{key}: unknown provider {r.provider!r}")
            if not r.model:
                out.append(f"{key}: model not pinned yet (P0.6)")
        for a, b in self.family_must_differ:
            ra, rb = self.route(profile, a), self.route(profile, b)
            fa, fb = self.family(ra), self.family(rb)
            if "unknown" in (fa, fb) or fa == fb:
                out.append(f"{a} ({fa}) and {b} ({fb}) must use different model families")
        return out


def _route(key: str, d: dict[str, Any]) -> Route:
    d = dict(d)
    fb = d.pop("fallback", None)
    harness = d.pop("harness", "direct")
    provider = d.pop("provider")
    model = d.pop("model", "") or ""
    fallback = _route(f"{key}.fallback", {"harness": harness, **fb}) if fb else None
    return Route(key=key, harness=harness, provider=provider, model=model, extra=d, fallback=fallback)


def load_routing(path: Path = ROUTING_FILE) -> RoutingConfig:
    raw = path.read_bytes()
    doc = yaml.safe_load(raw)
    profiles = {
        name: {k: _route(k, v) for k, v in (routes or {}).items()} for name, routes in doc.get("profiles", {}).items()
    }
    return RoutingConfig(
        version=int(doc["version"]),
        sha=sha256_hex(raw)[:12],
        harnesses=doc.get("harnesses", {}),
        providers=doc.get("providers", {}),
        profiles=profiles,
        family_must_differ=[tuple(p) for p in doc.get("family_must_differ", [])],
    )
