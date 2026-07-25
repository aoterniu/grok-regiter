"""Capability-aware provider resolution; no model-name substring routing."""
from __future__ import annotations

from dataclasses import dataclass
from grok2api.providers.base import ModelSpec, ProviderUnavailable
from grok2api.providers.openai import repository as openai_repository
from grok2api.upstream.models import load_models_from_cache, resolve_model as resolve_grok_model


@dataclass(frozen=True)
class Route:
    provider: str
    model: ModelSpec


def _grok_specs() -> list[ModelSpec]:
    out: list[ModelSpec] = []
    for item in load_models_from_cache():
        model_id = str(item.get("id") or "").strip()
        if model_id:
            out.append(ModelSpec(id=model_id, provider="grok", upstream_id=model_id, capabilities=frozenset({"chat", "responses", "messages", "vision", "tools"}), priority=100, display_name=item.get("name"), metadata={"owned_by": item.get("owned_by", "xai")}))
    return out


def all_models() -> list[ModelSpec]:
    specs = [*openai_repository.list_models(), *_grok_specs()]
    # Same public id is legal across providers.  Keep all candidates; display
    # code disambiguates the collision by including provider metadata.
    return sorted((s for s in specs if s.enabled), key=lambda s: (s.id, s.priority, s.provider))


def resolve(*, model_id: str | None, explicit_provider: str | None = None, capability: str = "chat") -> Route:
    provider = (explicit_provider or "").strip().lower() or None
    if provider not in (None, "openai", "grok"):
        raise ProviderUnavailable("unknown provider")
    requested = (model_id or "").strip()
    candidates = [s for s in all_models() if (not provider or s.provider == provider) and capability in s.capabilities]
    if requested:
        exact = [s for s in candidates if s.id == requested]
        if exact:
            if provider is None and len({s.provider for s in exact}) > 1:
                # A public id is intentionally allowed to exist in more than
                # one provider catalog. Never let tuple sorting silently make
                # that policy decision: callers must select /openai or /grok,
                # or configure a distinct alias before enabling unified routes.
                raise ProviderUnavailable(
                    "model is configured by multiple providers; use an explicit provider endpoint or a routing alias"
                )
            return Route(exact[0].provider, exact[0])
        # Grok aliases are maintained by the legacy catalog, but only after
        # provider/capability filtering; aliases do not select OpenAI by name.
        if provider in (None, "grok"):
            grok_id = resolve_grok_model(requested)
            hit = next((s for s in candidates if s.provider == "grok" and s.id == grok_id), None)
            if hit:
                return Route("grok", hit)
        raise ProviderUnavailable("requested model is not enabled for this capability")
    if provider == "openai":
        if candidates:
            return Route("openai", candidates[0])
        raise ProviderUnavailable("no enabled OpenAI model")
    grok = next((s for s in candidates if s.provider == "grok"), None)
    if grok:
        return Route("grok", grok)
    if candidates:
        return Route(candidates[0].provider, candidates[0])
    raise ProviderUnavailable("no enabled model supports this capability")


def public_models() -> list[dict]:
    import time
    now = int(time.time())
    out: list[dict] = []
    for spec in all_models():
        item = {"id": spec.id, "object": "model", "created": now, "owned_by": spec.metadata.get("owned_by") or spec.provider, "provider": spec.provider, "capabilities": sorted(spec.capabilities)}
        if spec.display_name:
            item["name"] = spec.display_name
        out.append(item)
    return out
