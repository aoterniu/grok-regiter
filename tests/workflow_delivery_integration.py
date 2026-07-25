"""Workflow delivery integration tests — temp PG + Redis.

Requires OMNIBRIDGE_WORKFLOW_INTEGRATION=1.
Covers fake adapter failure/retry, idempotency, dual worker fencing,
stale worker fencing, max attempts -> dead_letter, destination routing.
"""
from __future__ import annotations

import os
import time
import unittest
import uuid

if os.getenv("OMNIBRIDGE_WORKFLOW_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_WORKFLOW_INTEGRATION=1")

os.environ.setdefault("FEATURE_WORKFLOW", "1")
os.environ.setdefault("OMNIBRIDGE_WORKFLOW", "1")

from grok2api.store.pg import connection, get_pool
from grok2api.store import redis_client as rc
from grok2api.workflow import repository as repo
from grok2api.workflow import delivery as dlv
from grok2api.workflow.adapters.fake import (
    FakeAdapter,
    DEST_SUB2API,
    DEST_NOVAAPI,
    DEST_CPA,
    get_fake_adapter,
    reset_fake_adapters,
)
from grok2api.features import workflow_enabled


class DeliveryIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert workflow_enabled()
        get_pool()
        assert rc.redis_enabled(), "Redis required"

    def setUp(self) -> None:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM workflow_events WHERE true")
                cur.execute("DELETE FROM workflow_steps WHERE true")
                cur.execute("DELETE FROM workflow_dead_letters WHERE true")
                cur.execute("DELETE FROM workflow_attempts WHERE true")
                cur.execute("DELETE FROM workflow_dispatch_outbox WHERE true")
                cur.execute("DELETE FROM delivery_jobs WHERE true")
                cur.execute("DELETE FROM workflow_jobs WHERE true")
            conn.commit()
        c = rc.get_client()
        if c is not None:
            for key in c.scan_iter(match="g2a:wf:stream:*"):
                c.delete(key)
            for key in c.scan_iter(match="g2a:wf:lease:*"):
                c.delete(key)
            for key in c.scan_iter(match="g2a:wf:cancel:*"):
                c.delete(key)
        reset_fake_adapters()

    # ── Test 1: Fake failure then retry -> delivered ────────────────────────

    def test_fail_then_retry_delivered(self) -> None:
        """Delivery fails first N times, then succeeds on retry."""
        idem_key = "idem-" + uuid.uuid4().hex[:8]
        dlv_job = repo.create_delivery_job(
            source_type="test",
            source_id="src-1",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_key,
            payload={"fail_n_times": 2, "message": "hello"},
            max_attempts=5,
        )
        self.assertIsNotNone(dlv_job)

        # First delivery attempt: should fail (fail_n_times=2)
        r1 = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(r1), 1)
        self.assertEqual(r1[0]["status"], "retry_wait")
        self.assertEqual(r1[0]["destination_type"], DEST_SUB2API)

        # Force next_run_at to past so promote works
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE delivery_jobs SET next_run_at=now() - interval '1 second' WHERE id=%s", (dlv_job["id"],))
            conn.commit()

        # Promote retry so it becomes pending again
        repo.promote_delivery_retry(limit=50)

        # Second delivery attempt: should fail again
        r2 = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(r2), 1)
        self.assertEqual(r2[0]["status"], "retry_wait")

        # Force next_run_at to past again
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE delivery_jobs SET next_run_at=now() - interval '1 second' WHERE id=%s", (dlv_job["id"],))
            conn.commit()

        # Promote again
        repo.promote_delivery_retry(limit=50)

        # Third delivery attempt: should succeed
        r3 = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(r3), 1)
        self.assertEqual(r3[0]["status"], "delivered")

        # Verify final state
        final = repo.get_delivery_job_by_idem(DEST_SUB2API, idem_key)
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "delivered")

    # ── Test 2: Adapter idempotency_key dedup ───────────────────────────────

    def test_delivery_idempotency_key_dedup(self) -> None:
        """Same idempotency_key creates only one delivery_job row."""
        idem_key = "dedup-" + uuid.uuid4().hex[:8]
        d1 = repo.create_delivery_job(
            source_type="test", source_id="src-1",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_key,
            payload={"message": "first"},
            max_attempts=3,
        )
        d2 = repo.create_delivery_job(
            source_type="test", source_id="src-2",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_key,
            payload={"message": "second"},
            max_attempts=3,
        )
        # Same destination_type + idempotency_key -> same row
        self.assertEqual(d1["id"], d2["id"])
        self.assertEqual(d1["status"], "pending")

        # Deliver once
        r1 = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(r1), 1)

        # Fake adapter should have been called only once for this key
        adapter = get_fake_adapter(DEST_SUB2API)
        self.assertEqual(adapter.call_count(idem_key), 1)

    # ── Test 3: Dual worker single lease ───────────────────────────────────

    def test_dual_worker_delivery_fencing(self) -> None:
        """Two workers claim same delivery; only one wins."""
        idem_key = "fence-" + uuid.uuid4().hex[:8]
        dlv_job = repo.create_delivery_job(
            source_type="test", source_id="src-1",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_key,
            payload={"message": "fence"},
            max_attempts=3,
        )
        self.assertIsNotNone(dlv_job)

        # Worker A claims
        claimed_a = repo.claim_delivery(limit=5)
        self.assertEqual(len(claimed_a), 1)
        self.assertEqual(claimed_a[0]["id"], dlv_job["id"])

        # Worker B tries to claim - should get nothing (FOR UPDATE SKIP LOCKED)
        claimed_b = repo.claim_delivery(limit=5)
        self.assertEqual(len(claimed_b), 0, "second worker should not claim same delivery")

    # ── Test 4: Stale delivery worker fencing ───────────────────────────────

    def test_stale_delivery_worker_fencing(self) -> None:
        """Stale worker's complete/fail on delivery is rejected."""
        idem_key = "stale-" + uuid.uuid4().hex[:8]
        dlv_job = repo.create_delivery_job(
            source_type="test", source_id="src-1",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_key,
            payload={"message": "stale"},
            max_attempts=3,
        )
        self.assertIsNotNone(dlv_job)

        # Worker A claims
        claimed = repo.claim_delivery(limit=5)
        self.assertGreaterEqual(len(claimed), 1)
        actual_owner = claimed[0].get("lease_owner", "")
        actual_token = claimed[0].get("lease_token", "")
        self.assertTrue(actual_owner and actual_token, "lease_owner and lease_token must be set")

        # Worker B tries to complete (stale - wrong owner)
        ok = repo.complete_delivery(dlv_job["id"], owner="worker-b", token="wrong-token")
        self.assertFalse(ok, "stale worker should not be able to complete")

        # Worker A completes successfully
        ok = repo.complete_delivery(dlv_job["id"], owner=actual_owner, token=actual_token)
        self.assertTrue(ok, "actual owner should be able to complete")

    # ── Test 5: Max attempts -> dead_letter ─────────────────────────────────

    def test_delivery_max_attempts_dead_letter(self) -> None:
        """Delivery exceeding max_attempts goes to dead_letter."""
        idem_key = "maxretry-" + uuid.uuid4().hex[:8]
        dlv_job = repo.create_delivery_job(
            source_type="test", source_id="src-1",
            destination_type=DEST_CPA,
            idempotency_key=idem_key,
            payload={"always_fail": True},
            max_attempts=2,
        )
        self.assertIsNotNone(dlv_job)

        # Attempt 1: fail
        r1 = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(r1), 1)
        # Should be retry_wait (attempt 1 < max 2)
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status, attempt FROM delivery_jobs WHERE id=%s", (dlv_job["id"],))
                status, attempt = cur.fetchone()
        self.assertEqual(status, "retry_wait")
        self.assertEqual(attempt, 1)

        # Force next_run_at to past
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE delivery_jobs SET next_run_at=now() - interval '1 second' WHERE id=%s", (dlv_job["id"],))
            conn.commit()

        # Promote retry
        repo.promote_delivery_retry(limit=50)

        # Attempt 2: fail -> dead_letter (attempt 2 >= max 2)
        r2 = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(r2), 1)

        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM delivery_jobs WHERE id=%s", (dlv_job["id"],))
                status = cur.fetchone()[0]
        self.assertEqual(status, "dead_letter", "should be dead_letter after max attempts")

    # ── Test 6: Destination type routing ────────────────────────────────────

    def test_destination_type_routing(self) -> None:
        """Different destination_type values go to different adapter instances."""
        idem_a = "route-a-" + uuid.uuid4().hex[:8]
        idem_b = "route-b-" + uuid.uuid4().hex[:8]

        repo.create_delivery_job(
            source_type="test", source_id="src-1",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_a,
            payload={"message": "sub2api"},
            max_attempts=3,
        )
        repo.create_delivery_job(
            source_type="test", source_id="src-2",
            destination_type=DEST_NOVAAPI,
            idempotency_key=idem_b,
            payload={"message": "novaapi"},
            max_attempts=3,
        )

        # Process both
        results = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(results), 2)

        statuses = {r["destination_type"]: r["status"] for r in results}
        self.assertEqual(statuses.get(DEST_SUB2API), "delivered")
        self.assertEqual(statuses.get(DEST_NOVAAPI), "delivered")

        # Each adapter should have been called independently
        sub2_adapter = get_fake_adapter(DEST_SUB2API)
        nova_adapter = get_fake_adapter(DEST_NOVAAPI)
        self.assertEqual(sub2_adapter.call_count(idem_a), 1)
        self.assertEqual(nova_adapter.call_count(idem_b), 1)

    # ── Test 7: No real network ─────────────────────────────────────────────

    def test_no_real_network(self) -> None:
        """All delivery is done via fake adapters, no real HTTP."""
        idem_key = "nonet-" + uuid.uuid4().hex[:8]
        dlv_job = repo.create_delivery_job(
            source_type="test", source_id="src-1",
            destination_type=DEST_SUB2API,
            idempotency_key=idem_key,
            payload={"message": "safe"},
            max_attempts=3,
        )
        self.assertIsNotNone(dlv_job)
        results = dlv.process_delivery_once(limit=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "delivered")
        # Verify it was delivered via the fake adapter
        adapter = get_fake_adapter(DEST_SUB2API)
        self.assertEqual(adapter.call_count(idem_key), 1)

    # ── Helper: get delivery_job by destination_type + idempotency_key ──────

    def get_delivery_job_by_idem(self, table: str, idem_key: str): ...  # used as utility


# Add a helper to repo
def get_delivery_job_by_idem(destination_type: str, idempotency_key: str) -> dict | None:
    """Get delivery job by destination_type + idempotency_key."""
    from grok2api.store.pg import connection
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, source_type, source_id, destination_type, project_id,
                          status, idempotency_key, payload_reference,
                          attempt, max_attempts, next_run_at,
                          lease_owner, lease_token, lease_version, lease_expires_at,
                          last_error_code, last_error_redacted, created_at, updated_at, finished_at
                   FROM delivery_jobs
                   WHERE destination_type=%s AND idempotency_key=%s""",
                (destination_type, idempotency_key),
            )
            row = cur.fetchone()
    if not row:
        return None
    keys = (
        "id", "source_type", "source_id", "destination_type", "project_id",
        "status", "idempotency_key", "payload_reference",
        "attempt", "max_attempts", "next_run_at",
        "lease_owner", "lease_token", "lease_version", "lease_expires_at",
        "last_error_code", "last_error_redacted", "created_at", "updated_at", "finished_at",
    )
    result = dict(zip(keys, row))
    pr = result.get("payload_reference")
    if isinstance(pr, str):
        import json
        try:
            result["payload_reference"] = json.loads(pr)
        except Exception:
            result["payload_reference"] = {}
    return result


# Monkey-patch onto DeliveryIntegration for convenience
DeliveryIntegration.get_delivery_job_by_idem = staticmethod(get_delivery_job_by_idem)
repo.get_delivery_job_by_idem = get_delivery_job_by_idem


if __name__ == "__main__":
    unittest.main(verbosity=2)