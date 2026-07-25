"""Fake delivery adapters for integration testing.

No real HTTP calls. Supports configurable failure modes:
  - fail_n_times: fail the first N deliveries, succeed on N+1
  - always_fail: always return failure
  - succeed: always succeed (default)

Idempotency key tracking prevents duplicate external side-effect counts.
"""
from __future__ import annotations

import threading
from typing import Any

from .base import DeliveryAdapter, DeliveryResult


class FakeAdapter(DeliveryAdapter):
    """Fake delivery adapter with configurable failure modes.

    Thread-safe: maintains a shared counter per idempotency_key.
    """

    def __init__(self, destination_type: str = "fake"):
        self._destination_type = destination_type
        # idempotency_key -> how many times deliver() was called
        self._call_count: dict[str, int] = {}
        self._lock = threading.Lock()
        # Configured per-call failure modes (set by test setup)
        self._fail_modes: dict[str, dict[str, Any]] = {}

    def set_fail_mode(
        self,
        idempotency_key: str,
        *,
        fail_n_times: int = 0,
        always_fail: bool = False,
    ) -> None:
        """Configure failure mode for a specific idempotency_key."""
        with self._lock:
            self._fail_modes[idempotency_key] = {
                "fail_n_times": fail_n_times,
                "always_fail": always_fail,
            }

    def deliver(
        self,
        payload: dict[str, Any],
        *,
        idempotency_key: str,
        destination_type: str,
    ) -> DeliveryResult:
        with self._lock:
            count = self._call_count.get(idempotency_key, 0) + 1
            self._call_count[idempotency_key] = count
            mode = self._fail_modes.get(idempotency_key, {})

        fail_n = mode.get("fail_n_times", 0)
        always_fail = mode.get("always_fail", False)

        if always_fail:
            return DeliveryResult(
                ok=False,
                destination_type=destination_type,
                idempotency_key=idempotency_key,
                error_code="always_fail",
                error_message="configured to always fail",
            )

        if fail_n > 0 and count <= fail_n:
            return DeliveryResult(
                ok=False,
                destination_type=destination_type,
                idempotency_key=idempotency_key,
                error_code="transient_failure",
                error_message=f"transient failure {count}/{fail_n}",
            )

        return DeliveryResult(
            ok=True,
            destination_type=destination_type,
            idempotency_key=idempotency_key,
        )

    def call_count(self, idempotency_key: str) -> int:
        with self._lock:
            return self._call_count.get(idempotency_key, 0)


# Singleton registry of fake adapters, keyed by destination_type
_fake_adapters: dict[str, FakeAdapter] = {}
_fake_adapters_lock = threading.Lock()


def get_fake_adapter(destination_type: str) -> FakeAdapter:
    """Get or create a fake adapter for a destination type."""
    with _fake_adapters_lock:
        if destination_type not in _fake_adapters:
            _fake_adapters[destination_type] = FakeAdapter(destination_type)
        return _fake_adapters[destination_type]


def reset_fake_adapters() -> None:
    """Clear all fake adapter state (for test setUp)."""
    with _fake_adapters_lock:
        _fake_adapters.clear()


def get_adapter(destination_type: str) -> FakeAdapter:
    """Resolve adapter for a destination type.

    In test mode, always returns a fake adapter.
    Real adapters (sub2api/novaapi/cpa) would be resolved here
    when configured via environment.
    """
    return get_fake_adapter(destination_type)


# ── Destination type constants for tests ────────────────────────────────────

DEST_SUB2API = "sub2api"
DEST_NOVAAPI = "novaapi"
DEST_CPA = "cpa"