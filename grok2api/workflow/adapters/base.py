"""Base adapter interface for delivery destinations.

Each adapter implements:
  - deliver(payload, *, idempotency_key, destination_type) -> DeliveryResult

Adapters are stateless singletons injected by the delivery engine.
No real HTTP calls are made in this module — fake adapters for testing
live in ``fake.py``, and real adapters (sub2api, novaapi, cpa) are
imported only when explicitly configured.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class DeliveryResult:
    """Result of a delivery attempt."""
    ok: bool
    destination_type: str
    idempotency_key: str
    error_code: str = ""
    error_message: str = ""


class DeliveryAdapter(Protocol):
    """Protocol for destination-specific delivery adapters.

    The ``deliver`` method is called by the delivery engine after
    claiming a delivery_job. It must be idempotent with respect to
    ``idempotency_key`` — the same key must produce the same external
    effect (or no effect on repeat).
    """

    def deliver(
        self,
        payload: dict[str, Any],
        *,
        idempotency_key: str,
        destination_type: str,
    ) -> DeliveryResult:
        """Deliver a payload to the destination.

        Args:
            payload: The payload to deliver (already redacted/validated).
            idempotency_key: Stable key for idempotent delivery.
            destination_type: The destination type (e.g. 'sub2api', 'novaapi', 'cpa').

        Returns:
            DeliveryResult with ok=True on success, ok=False on failure.
        """
        ...