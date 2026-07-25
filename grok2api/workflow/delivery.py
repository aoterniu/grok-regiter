"""Delivery job engine — claim, deliver, complete/fail with lease fencing.

State machine (PG authority, using delivery_jobs table):
  pending → leased → delivering → delivered
                   ↘ retry_wait → pending
                   ↘ dead_letter

Lease fencing: owner/token/version; stale worker complete/fail rejected.
Local success is never rolled back when remote delivery fails.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from grok2api.workflow import repository as repo
from grok2api.workflow.adapters.fake import get_adapter
from grok2api.workflow.redaction import redact_error

log = logging.getLogger("grok2api.workflow.delivery")

DELIVERY_LEASE_TTL = 60
DELIVERY_RETRY_DELAY_SEC = 10


def process_delivery_once(
    *,
    limit: int = 5,
    owner: str | None = None,
) -> list[dict[str, Any]]:
    """Claim and deliver at most *limit* delivery jobs.

    Returns a list of result dicts with status for each delivery.
    """
    import secrets
    owner = owner or f"delivery-worker:{secrets.token_hex(8)}"
    claimed = repo.claim_delivery(limit=limit)
    results: list[dict[str, Any]] = []

    for d in claimed:
        delivery_id = d["id"]
        dest_type = d["destination_type"]
        idem_key = d["idempotency_key"]
        payload_ref = d.get("payload_reference") or {}
        d_owner = d.get("lease_owner", owner)
        d_token = d.get("lease_token", "")
        d_version = d.get("lease_version", 0)

        try:
            # Resolve adapter
            adapter = get_adapter(dest_type)

            # Set fail mode from payload
            fail_n = int(payload_ref.get("fail_n_times", 0))
            always_fail = bool(payload_ref.get("always_fail", False))
            if fail_n > 0 or always_fail:
                adapter.set_fail_mode(idem_key, fail_n_times=fail_n, always_fail=always_fail)

            # Deliver
            result = adapter.deliver(
                payload_ref,
                idempotency_key=idem_key,
                destination_type=dest_type,
            )

            if result.ok:
                ok = repo.complete_delivery(delivery_id, owner=d_owner,
                                            token=d_token, version=d_version)
                if ok:
                    results.append({
                        "delivery_id": delivery_id,
                        "status": "delivered",
                        "destination_type": dest_type,
                    })
                else:
                    # Lease lost on complete — another worker may have taken over
                    results.append({
                        "delivery_id": delivery_id,
                        "status": "lease_lost",
                        "destination_type": dest_type,
                    })
            else:
                # Local success is NOT rolled back when remote delivery fails
                _fail_and_retry(delivery_id, d, result.error_code,
                                result.error_message, owner=d_owner,
                                token=d_token, version=d_version)
                results.append({
                    "delivery_id": delivery_id,
                    "status": "retry_wait",
                    "destination_type": dest_type,
                    "error_code": result.error_code,
                })

        except Exception as exc:
            code = getattr(exc, "code", None) or type(exc).__name__
            log.warning("delivery %s error: %s", delivery_id, code)
            _fail_and_retry(delivery_id, d, str(code)[:80],
                            redact_error(exc), owner=d_owner,
                            token=d_token, version=d_version)
            results.append({
                "delivery_id": delivery_id,
                "status": "error",
                "error_code": str(code)[:80],
            })

    return results


def _fail_and_retry(
    delivery_id: str,
    d: dict[str, Any],
    error_code: str,
    error_message: str,
    *,
    owner: str,
    token: str | None = None,
    version: int | None = None,
) -> None:
    """Mark delivery as failed, retry if attempts remain."""
    d_owner = d.get("lease_owner", owner)
    attempt = int(d.get("attempt", 0))
    max_attempts = int(d.get("max_attempts", 5))
    retry = attempt < max_attempts
    repo.fail_delivery(
        delivery_id,
        owner=d_owner,
        token=token,
        version=version,
        error_code=str(error_code)[:80],
        error_redacted=str(error_message)[:500],
        retry=retry,
        retry_delay_sec=DELIVERY_RETRY_DELAY_SEC,
    )


def run_delivery_cycle(
    *,
    limit: int = 5,
    promote: bool = True,
    max_retries: int = 50,
) -> int:
    """Run one cycle of delivery processing.

    Returns number of delivery jobs processed.
    """
    results = process_delivery_once(limit=limit)
    return len(results)