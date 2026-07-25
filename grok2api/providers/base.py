"""Provider contracts used by the unified router."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ModelSpec:
    id: str
    provider: str
    upstream_id: str
    capabilities: frozenset[str] = field(default_factory=lambda: frozenset({"chat"}))
    priority: int = 100
    enabled: bool = True
    display_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ProviderUnavailable(RuntimeError):
    code = "provider_unavailable"


class UnsupportedCapability(ProviderUnavailable):
    code = "unsupported_capability"


class AIProvider(Protocol):
    name: str

    async def chat(self, *, model: ModelSpec, payload: dict[str, Any], account_id: str | None = None) -> Any: ...
    async def list_models(self) -> list[ModelSpec]: ...
