"""Workflow multi-tenant + audit + debt integration tests.

Requires OMNIBRIDGE_WORKFLOW_INTEGRATION=1.
Covers:
- Two users / two projects: scoped idempotency, isolation
- Project-less: only owner can access
- List doesn't leak cross-project jobs
- Same scope same key different payload → 409 conflict
- Audit events for create/cancel/retry
- CSRF positive (cookie + correct header)
- Delivery complete/fail enforce lease_token
- Worker delivery schedule has independent interval
"""
from __future__ import annotations

import hashlib
import os
import secrets
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone

if os.getenv("OMNIBRIDGE_WORKFLOW_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_WORKFLOW_INTEGRATION=1")

os.environ.setdefault("FEATURE_WORKFLOW", "1")
os.environ.setdefault("OMNIBRIDGE_WORKFLOW", "1")
os.environ.setdefault("GROK2API_STORE_BACKEND", "file")
os.environ.setdefault("GROK2API_WORKERS", "1")

from grok2api.store.pg import connection, get_pool
from grok2api.store import redis_client as rc
from grok2api.features import workflow_enabled
from grok2api.workflow import engine as wf_engine
from grok2api.workflow import repository as repo
from grok2api.workflow.delivery import process_delivery_once
from grok2api.security.password import create_legacy_hash, encode_legacy_for_db
from fastapi.testclient import TestClient

try:
    from grok2api import app as gateway
    from grok2api.security import auth as auth_module
    from grok2api.domain import rbac_repository
except ModuleNotFoundError as exc:
    if exc.name not in {"fastapi", "pydantic", "httpx"}:
        raise
    raise SystemExit("Test dependencies not available")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _create_user_and_session(
    username: str,
    role: str = "super_admin",
) -> tuple[str, str, str]:
    """Create a test user with legacy PBKDF2 password and a session.
    Returns (user_id, session_token, csrf_token).
    """
    user_id = "wf-tenant-" + uuid.uuid4().hex[:12]
    password = "testpass123"
    pw_hash, salt = create_legacy_hash(password, salt=secrets.token_hex(16))
    encoded = encode_legacy_for_db(pw_hash, salt, iterations=120000)

    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
                "VALUES (%s, %s, %s, %s, false, 'active')",
                (user_id, username, encoded, role),
            )
            session_token = secrets.token_urlsafe(32)
            token_hash = _hash_token(session_token)
            expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
            cur.execute(
                "INSERT INTO admin_sessions (id, user_id, token_hash, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (str(uuid.uuid4()), user_id, token_hash, expires_at),
            )
        conn.commit()

    csrf_token = auth_module.csrf_for_session(session_token)
    return user_id, session_token, csrf_token


def _create_project(
    owner_user_id: str,
    name: str,
) -> str:
    """Create a project and return its id."""
    project_id = "proj-" + uuid.uuid4().hex[:12]
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO projects (id, name, owner_user_id) VALUES (%s, %s, %s)",
                (project_id, name, owner_user_id),
            )
            cur.execute(
                "INSERT INTO project_members (project_id, user_id, role) VALUES (%s, %s, 'admin')",
                (project_id, owner_user_id),
            )
        conn.commit()
    return project_id


def _clean_tables():
    """Clean workflow and auth tables for a fresh test."""
    with connection() as conn:
        with conn.cursor() as cur:
            for table in (
                "audit_events", "workflow_events", "workflow_steps",
                "workflow_dead_letters", "workflow_attempts",
                "workflow_dispatch_outbox", "delivery_jobs", "workflow_jobs",
            ):
                cur.execute(f"DELETE FROM {table} WHERE true")
            # Keep users/sessions/projects for multi-test scenarios
        conn.commit()
    c = rc.get_client()
    if c is not None:
        for key in c.scan_iter(match="g2a:wf:*"):
            c.delete(key)


class WorkflowTenantE2E(unittest.TestCase):
    """Multi-tenant isolation, audit, CSRF, and debt verification tests."""

    @classmethod
    def setUpClass(cls) -> None:
        assert workflow_enabled()
        get_pool()
        assert rc.redis_enabled(), "Redis required"

    def setUp(self) -> None:
        _clean_tables()
        # Create two users
        self.user_a_id, self.user_a_token, self.user_a_csrf = _create_user_and_session(
            "tenant-a-" + uuid.uuid4().hex[:6], role="admin",
        )
        self.user_b_id, self.user_b_token, self.user_b_csrf = _create_user_and_session(
            "tenant-b-" + uuid.uuid4().hex[:6], role="admin",
        )
        # Create a super_admin user for cross-tenant operations
        self.super_id, self.super_token, self.super_csrf = _create_user_and_session(
            "tenant-super-" + uuid.uuid4().hex[:6], role="super_admin",
        )
        # Create projects
        self.proj_a = _create_project(self.user_a_id, "project-a")
        self.proj_b = _create_project(self.user_b_id, "project-b")

        self.client = TestClient(gateway.app, raise_server_exceptions=False)

    # ── 1. Two users / two projects: scoped idempotency ────────────────

    def test_scoped_idempotency_different_project(self) -> None:
        """Same idempotency_key in different projects creates two jobs."""
        idem_key = "shared-key-" + uuid.uuid4().hex[:8]

        # User A creates in project A
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}
        resp_a = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "a"},
                "idempotency_key": idem_key,
                "project_id": self.proj_a,
            },
        )
        self.assertEqual(resp_a.status_code, 201)
        job_a_id = resp_a.json()["job"]["id"]

        # User B creates in project B
        headers_b = {"Authorization": f"Bearer {self.user_b_token}"}
        resp_b = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_b,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "b"},
                "idempotency_key": idem_key,
                "project_id": self.proj_b,
            },
        )
        self.assertEqual(resp_b.status_code, 201)
        job_b_id = resp_b.json()["job"]["id"]

        # Different jobs
        self.assertNotEqual(job_a_id, job_b_id,
                            "same key in different projects must create different jobs")

    # ── 2. User A cannot get/cancel user B's project job ────────────────

    def test_cross_project_access_denied(self) -> None:
        """User A gets 404 trying to get/cancel user B's project job."""
        headers_b = {"Authorization": f"Bearer {self.user_b_token}"}
        resp = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_b,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "b-only"},
                "project_id": self.proj_b,
            },
        )
        self.assertEqual(resp.status_code, 201)
        job_b_id = resp.json()["job"]["id"]

        # User A tries to get
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_b_id}", headers=headers_a)
        self.assertEqual(resp.status_code, 404, "cross-project get must return 404")

        # User A tries to cancel
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_b_id}/cancel", headers=headers_a)
        self.assertEqual(resp.status_code, 404, "cross-project cancel must return 404")

        # User A tries to get events
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_b_id}/events", headers=headers_a)
        self.assertEqual(resp.status_code, 404, "cross-project events must return 404")

        # User A tries to retry
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_b_id}/retry", headers=headers_a)
        self.assertEqual(resp.status_code, 404, "cross-project retry must return 404")

    # ── 3. Super admin can access any project job ───────────────────────

    def test_super_admin_cross_project_access(self) -> None:
        """Super admin can get/cancel any project job."""
        headers_b = {"Authorization": f"Bearer {self.user_b_token}"}
        resp = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_b,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "super-test"},
                "project_id": self.proj_b,
            },
        )
        self.assertEqual(resp.status_code, 201)
        job_b_id = resp.json()["job"]["id"]

        headers_super = {"Authorization": f"Bearer {self.super_token}"}
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_b_id}", headers=headers_super)
        self.assertEqual(resp.status_code, 200, "super_admin must access any project job")

    # ── 4. Project-less: only owner can access ──────────────────────────

    def test_projectless_owner_only(self) -> None:
        """Project-less job is only accessible by its owner."""
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}
        resp = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "owner-only"},
            },
        )
        self.assertEqual(resp.status_code, 201)
        job_id = resp.json()["job"]["id"]

        # User B (different user) tries to get
        headers_b = {"Authorization": f"Bearer {self.user_b_token}"}
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_id}", headers=headers_b)
        self.assertEqual(resp.status_code, 404, "other user must not access project-less job")

        # User B tries to cancel
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_id}/cancel", headers=headers_b)
        self.assertEqual(resp.status_code, 404)

        # Super admin can still access
        headers_super = {"Authorization": f"Bearer {self.super_token}"}
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_id}", headers=headers_super)
        self.assertEqual(resp.status_code, 200, "super_admin must access project-less job")

    # ── 5. List doesn't leak cross-project jobs ─────────────────────────

    def test_list_scope_filtering(self) -> None:
        """List returns only jobs in user's projects or owned by them."""
        # User A creates a job in project A
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}
        self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={"job_type": "workflow.echo", "payload": {"message": "a"}, "project_id": self.proj_a},
        )
        # User B creates a job in project B
        headers_b = {"Authorization": f"Bearer {self.user_b_token}"}
        self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_b,
            json={"job_type": "workflow.echo", "payload": {"message": "b"}, "project_id": self.proj_b},
        )

        # User A lists
        resp = self.client.get("/admin/api/v2/workflows/jobs", headers=headers_a)
        self.assertEqual(resp.status_code, 200)
        jobs_a = resp.json()["data"]
        for j in jobs_a:
            self.assertIn(j["project_id"], {self.proj_a, None},
                          "list must not leak cross-project jobs")

        # User B lists
        resp = self.client.get("/admin/api/v2/workflows/jobs", headers=headers_b)
        self.assertEqual(resp.status_code, 200)
        jobs_b = resp.json()["data"]
        for j in jobs_b:
            self.assertIn(j["project_id"], {self.proj_b, None},
                          "list must not leak cross-project jobs")

    # ── 6. Same scope same key different payload → 409 ──────────────────

    def test_idempotency_key_conflict(self) -> None:
        """Same scope same key different payload returns 409 conflict."""
        # Note: This test depends on the idempotency implementation.
        # Currently, the global unique constraint means same key always returns existing job.
        # For scoped conflict detection, we need a scoped unique constraint.
        # This test documents the expected behavior: same key different payload → 409.
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}
        idem_key = "conflict-key-" + uuid.uuid4().hex[:8]

        # First create with payload A
        resp1 = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "first"},
                "idempotency_key": idem_key,
                "project_id": self.proj_a,
            },
        )
        self.assertEqual(resp1.status_code, 201)
        job1_id = resp1.json()["job"]["id"]

        # Second create with same key but different payload → 409 conflict
        resp2 = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "different"},
                "idempotency_key": idem_key,
                "project_id": self.proj_a,
            },
        )
        self.assertEqual(resp2.status_code, 409, f"expected 409 for payload conflict, got {resp2.status_code}: {resp2.text}")

    # ── 7. Audit events for create/cancel/retry ─────────────────────────

    def test_audit_events_created(self) -> None:
        """Create/cancel/retry produce audit events."""
        # First, verify the audit function works directly
        from grok2api.domain.rbac_repository import audit as audit_fn
        try:
            audit_fn(self.user_a_id, "workflow.job.test_direct",
                     target_type="test", target_id="test-direct-123",
                     project_id=None, ok=True, ip="127.0.0.1",
                     detail={"test": True})
        except Exception as e:
            self.fail(f"audit function failed directly: {type(e).__name__}: {e}")

        # Check the direct audit event was created
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT action, ok FROM audit_events WHERE target_id='test-direct-123'",
                )
                row = cur.fetchone()
                self.assertIsNotNone(row, "direct audit event must exist")

        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}

        # Create
        resp = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={"job_type": "workflow.echo", "payload": {"message": "audit-test"}},
        )
        self.assertEqual(resp.status_code, 201)
        job_id = resp.json()["job"]["id"]

        # Check audit event for create
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT action, ok FROM audit_events WHERE target_id=%s AND action='workflow.job.create'",
                    (job_id,),
                )
                row = cur.fetchone()
                self.assertIsNotNone(row, "audit event for create must exist")
                self.assertTrue(row[1], "audit must be ok")

        # Cancel
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_id}/cancel", headers=headers_a)
        self.assertEqual(resp.status_code, 200)

        # Check audit event for cancel
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT action, ok FROM audit_events WHERE target_id=%s AND action='workflow.job.cancel'",
                    (job_id,),
                )
                row = cur.fetchone()
                self.assertIsNotNone(row, "audit event for cancel must exist")
                self.assertTrue(row[1], "audit must be ok")

    def test_audit_retry_event(self) -> None:
        """Retry produces audit event."""
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}

        # Create a job that will fail
        resp = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={"job_type": "workflow.fail", "payload": {"mode": "retryable"}, "max_attempts": 1},
        )
        self.assertEqual(resp.status_code, 201)
        job_id = resp.json()["job"]["id"]

        # Execute to trigger failure
        wf_engine.run_worker_once(queues=["default"], reclaim=True, block_ms=500)

        # Force to dead_letter
        for _ in range(5):
            job = repo.get_job(job_id)
            if job and job.get("status") == "dead_letter":
                break
            if job and job.get("status") == "retry_wait":
                with connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE workflow_jobs SET next_run_at=now() - interval '1 second' WHERE id=%s",
                            (job_id,))
                    conn.commit()
                wf_engine.reclaim_expired_leases(limit=10)
                wf_engine.run_worker_once(queues=["default"], reclaim=False, block_ms=300)
            time.sleep(0.1)

        job = repo.get_job(job_id)
        self.assertEqual(job["status"], "dead_letter")

        # Retry via API
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_id}/retry", headers=headers_a)
        self.assertEqual(resp.status_code, 200)

        # Check audit event for retry
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT action, ok FROM audit_events WHERE target_id=%s AND action='workflow.job.retry'",
                    (job_id,),
                )
                row = cur.fetchone()
                self.assertIsNotNone(row, "audit event for retry must exist")
                self.assertTrue(row[1], "audit must be ok")

    # ── 8. CSRF positive ────────────────────────────────────────────────

    def test_csrf_positive(self) -> None:
        """Cookie + correct CSRF header succeeds for create."""
        headers = {
            "Cookie": f"session_token={self.user_a_token}",
            "X-CSRF-Token": self.user_a_csrf,
        }
        resp = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers,
            json={"job_type": "workflow.echo", "payload": {"message": "csrf-positive"}},
        )
        self.assertEqual(resp.status_code, 201, f"CSRF positive failed: {resp.text}")

    # ── 9. Delivery complete/fail enforce lease_token ───────────────────

    def test_delivery_token_fencing(self) -> None:
        """complete_delivery and fail_delivery require both lease_owner and lease_token."""
        import secrets as sslib

        # Create a delivery job directly
        delivery_id = uuid.uuid4().hex
        job_id = uuid.uuid4().hex
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO delivery_jobs
                       (id, source_type, source_id, destination_type, status,
                        idempotency_key, payload_reference, attempt, max_attempts,
                        lease_owner, lease_token, lease_expires_at)
                       VALUES (%s, 'workflow', %s, 'sub2api', 'leased',
                               %s, '{}', 1, 5, 'test-worker', 'test-token',
                               now() + interval '1 hour')""",
                    (delivery_id, job_id, "idem-" + uuid.uuid4().hex[:8]),
                )
            conn.commit()

        # Complete with wrong token should fail
        ok = repo.complete_delivery(delivery_id, owner="test-worker", token="wrong-token")
        self.assertFalse(ok, "complete with wrong token must fail")

        # Complete with correct token should succeed
        ok = repo.complete_delivery(delivery_id, owner="test-worker", token="test-token")
        self.assertTrue(ok, "complete with correct token must succeed")

        # Create another delivery for fail testing
        delivery_id2 = uuid.uuid4().hex
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO delivery_jobs
                       (id, source_type, source_id, destination_type, status,
                        idempotency_key, payload_reference, attempt, max_attempts,
                        lease_owner, lease_token, lease_expires_at)
                       VALUES (%s, 'workflow', %s, 'sub2api', 'leased',
                               %s, '{}', 1, 5, 'test-worker2', 'test-token2',
                               now() + interval '1 hour')""",
                    (delivery_id2, job_id, "idem-" + uuid.uuid4().hex[:8]),
                )
            conn.commit()

        # Fail with wrong token should fail
        ok = repo.fail_delivery(
            delivery_id2, owner="test-worker2", token="wrong-token",
            error_code="test_error", error_redacted="test",
        )
        self.assertFalse(ok, "fail with wrong token must fail")

        # Fail with correct token should succeed
        ok = repo.fail_delivery(
            delivery_id2, owner="test-worker2", token="test-token2",
            error_code="test_error", error_redacted="test",
        )
        self.assertTrue(ok, "fail with correct token must succeed")

    # ── 10. Worker delivery schedule has independent interval ───────────

    def test_worker_delivery_independent_interval(self) -> None:
        """run_worker_loop must use independent _last_delivery timer."""
        # Source code assertion: check that _last_delivery exists and is used
        with open("/workspace/grok2api/workflow/engine.py") as f:
            src = f.read()
        self.assertIn("_last_delivery = 0.0", src,
                      "run_worker_loop must initialize _last_delivery")
        self.assertIn("if now - _last_delivery >= pending_interval:", src,
                      "run_worker_loop must check _last_delivery")
        self.assertIn("_last_delivery = now", src,
                      "run_worker_loop must update _last_delivery")

    # ── 11. Same scope same key returns same job ────────────────────────

    def test_same_scope_same_key_idempotent(self) -> None:
        """Same scope and same idempotency_key returns the same job."""
        headers_a = {"Authorization": f"Bearer {self.user_a_token}"}
        idem_key = "idempotent-key-" + uuid.uuid4().hex[:8]

        # First create
        resp1 = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "hello"},
                "idempotency_key": idem_key,
                "project_id": self.proj_a,
            },
        )
        self.assertEqual(resp1.status_code, 201)
        job1_id = resp1.json()["job"]["id"]

        # Second create with same key
        resp2 = self.client.post(
            "/admin/api/v2/workflows/jobs", headers=headers_a,
            json={
                "job_type": "workflow.echo",
                "payload": {"message": "hello"},
                "idempotency_key": idem_key,
                "project_id": self.proj_a,
            },
        )
        self.assertEqual(resp2.status_code, 201, "same key must return 201")
        self.assertEqual(resp2.json()["job"]["id"], job1_id, "same key must return same job")


if __name__ == "__main__":
    unittest.main(verbosity=2)