"""Feature flags: new modules remain opt-in while legacy Grok stays default."""
from __future__ import annotations

import os


def enabled(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "1" if default else "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def openai_runtime_enabled() -> bool:
    return enabled("FEATURE_OPENAI_RUNTIME")


def unified_router_enabled() -> bool:
    """Whether legacy ``/v1/*`` paths may use the new provider router.

    Keeping this independent from ``FEATURE_OPENAI_RUNTIME`` allows a safe
    rollout through the explicit ``/openai/v1/*`` API first.
    """
    return enabled("FEATURE_UNIFIED_ROUTER")


def media_enabled() -> bool:
    return enabled("FEATURE_MEDIA_IMAGES") or enabled("FEATURE_MEDIA_VIDEO")


def search_enabled() -> bool:
    return enabled("FEATURE_SEARCH")


def vault_v2_enabled() -> bool:
    """Envelope Credential Vault V2 (default off)."""
    return enabled("FEATURE_VAULT_V2") or enabled("OMNIBRIDGE_VAULT_V2")


def workflow_enabled() -> bool:
    """Persistent Workflow engine (default off)."""
    return enabled("FEATURE_WORKFLOW") or enabled("OMNIBRIDGE_WORKFLOW")

