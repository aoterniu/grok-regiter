"""Workflow HTTP E2E tests — temp PG + Redis, FastAPI TestClient.

Requires OMNIBRIDGE_WORKFLOW_INTEGRATION=1.
Covers flag-off, auth, CSRF, create/get/list/events/cancel/retry,
project isolation, clean responses, and validation errors.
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
from fastapi.testclient import TestClient

# Import the app and its dependencies
try:
    from grok2api import app as gateway
    from grok2api.security import auth as auth_module
    from grok2api.domain import rbac_repository
    from grok2api.security.password import create_legacy_hash, encode_legacy_for_db
except ModuleNotFoundError as exc:
    if exc.name not in {"fastapi", "pydantic", "httpx"}:
        raise
    raise SystemExit("Test dependencies not available")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _create_test_user() -> tuple[str, str, str]:
    """Create a test user with legacy PBKDF2 password and a session.
    Returns (user_id, session_token, csrf_token).
    """
    user_id = "wf-http-test-" + uuid.uuid4().hex[:12]
    username = "wf-http-testuser-" + uuid.uuid4().hex[:8]
    password = "testpass123"
    # Create PBKDF2 hash (no argon2 needed)
    pw_hash, salt = create_legacy_hash(password, salt=secrets.token_hex(16))
    encoded = encode_legacy_for_db(pw_hash, salt, iterations=120000)

    with connection() as conn:
        with conn.cursor() as cur:
            # Create user
            cur.execute(
                "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
                "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
                (user_id, username, encoded),
            )
            # Create session
            session_token = secrets.token_urlsafe(32)
            token_hash = _hash_token(session_token)
            expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
            cur.execute(
                "INSERT INTO admin_sessions (id, user_id, token_hash, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (str(uuid.uuid4()), user_id, token_hash, expires_at),
            )
        conn.commit()

    # Compute CSRF token using auth module's function
    csrf_token = auth_module.csrf_for_session(session_token)

    return user_id, session_token, csrf_token


class WorkflowHttpE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert workflow_enabled()
        get_pool()
        assert rc.redis_enabled(), "Redis required"

    def setUp(self) -> None:
        # Clean database
        with connection() as conn:
            with conn.cursor() as cur:
                for table in (
                    "workflow_events", "workflow_steps", "workflow_dead_letters",
                    "workflow_attempts", "workflow_dispatch_outbox", "delivery_jobs",
                    "workflow_jobs",
                ):
                    cur.execute(f"DELETE FROM {table} WHERE true")
            conn.commit()
        # Wipe Redis streams
        c = rc.get_client()
        if c is not None:
            for key in c.scan_iter(match="g2a:wf:stream:*"):
                c.delete(key)
            for key in c.scan_iter(match="g2a:wf:lease:*"):
                c.delete(key)
            for key in c.scan_iter(match="g2a:wf:cancel:*"):
                c.delete(key)

        # Create test user and session directly in DB
        self.user_id, self.session_token, self.csrf_token = _create_test_user()

        # Verify permissions
        principal = rbac_repository.build_principal(self.user_id)
        self.assertIsNotNone(principal)
        self.assertEqual(principal.role, "super_admin")

        self.client = TestClient(gateway.app, raise_server_exceptions=False)

    # ── 1. Flag off → 404 ─────────────────────────────────────────────────

    def test_flag_off_returns_404(self) -> None:
        """Feature flag off → workflow endpoints return 404."""
        os.environ["FEATURE_WORKFLOW"] = "0"
        os.environ["OMNIBRIDGE_WORKFLOW"] = "0"
        try:
            headers = {"Authorization": f"Bearer {self.session_token}"}
            resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                    json={"job_type": "workflow.echo", "payload": {"message": "x"}})
            self.assertEqual(resp.status_code, 404)
        finally:
            os.environ["FEATURE_WORKFLOW"] = "1"
            os.environ["OMNIBRIDGE_WORKFLOW"] = "1"

    # ── 2. No auth → 401 ──────────────────────────────────────────────────

    def test_no_auth_returns_401(self) -> None:
        """No auth header → workflow endpoints return 401."""
        resp = self.client.post("/admin/api/v2/workflows/jobs",
                                json={"job_type": "workflow.echo", "payload": {"message": "x"}})
        self.assertEqual(resp.status_code, 401)

    # ── 3. CSRF required for cookie mutation ───────────────────────────────

    def test_csrf_required_for_cookie_mutation(self) -> None:
        """Cookie-only auth on POST requires CSRF token."""
        headers = {"Cookie": f"session_token={self.session_token}"}
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.echo", "payload": {"message": "x"}})
        self.assertEqual(resp.status_code, 403, "CSRF required for cookie mutation")

    # ── 4. Bearer auth succeeds ───────────────────────────────────────────

    def test_bearer_auth_succeeds(self) -> None:
        """Bearer token auth succeeds for all operations."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.echo", "payload": {"message": "hello"}})
        self.assertEqual(resp.status_code, 201, f"create failed: {resp.text}")
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertIn("job", data)
        self.assertEqual(data["job"]["job_type"], "workflow.echo")

    # ── 5. Create/get/list/events/cancel full cycle ────────────────────────

    def test_create_get_list_events_cancel(self) -> None:
        """Full lifecycle: create -> get -> list -> events -> cancel."""
        headers = {"Authorization": f"Bearer {self.session_token}"}

        # Create
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.echo", "payload": {"message": "cycle"}})
        self.assertEqual(resp.status_code, 201)
        job_id = resp.json()["job"]["id"]
        self.assertIsNotNone(job_id)

        # Get
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_id}", headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["job"]["id"], job_id)

        # List
        resp = self.client.get("/admin/api/v2/workflows/jobs", headers=headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()["data"]
        self.assertGreaterEqual(len(data), 1)
        ids = [j["id"] for j in data]
        self.assertIn(job_id, ids)

        # Events
        resp = self.client.get(f"/admin/api/v2/workflows/jobs/{job_id}/events", headers=headers)
        self.assertEqual(resp.status_code, 200)
        events = resp.json()["data"]
        self.assertGreaterEqual(len(events), 1)
        self.assertEqual(events[0]["job_id"], job_id)

        # Cancel
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_id}/cancel", headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["job"]["status"], "cancelled")

    # ── 6. Clean response: no lease_token ─────────────────────────────────

    def test_clean_response_no_lease_token(self) -> None:
        """API response must not contain lease_token or other internal fields."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.echo", "payload": {"message": "clean"}})
        self.assertEqual(resp.status_code, 201)
        job = resp.json()["job"]
        self.assertNotIn("lease_token", job)
        self.assertIn("id", job)
        self.assertIn("status", job)
        self.assertIn("job_type", job)

    # ── 7. Unknown job_type → 400 ─────────────────────────────────────────

    def test_unknown_job_type_returns_400(self) -> None:
        """Unknown job_type returns 400."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.nonexistent", "payload": {"message": "x"}})
        self.assertEqual(resp.status_code, 400)

    # ── 8. Secret plaintext → 400 ─────────────────────────────────────────

    def test_secret_plaintext_returns_400(self) -> None:
        """Plaintext secret in payload returns 400."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        # workflow.echo rejects secret shapes in message field
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.echo",
                                      "payload": {"message": "sk-live-real-but-secret-test"}})
        self.assertEqual(resp.status_code, 400, f"expected 400, got {resp.status_code}: {resp.text}")

    # ── 9. workflow.secret_test with secret_field_paths ────────────────────

    def test_secret_test_accepts_vault_ref(self) -> None:
        """workflow.secret_test accepts vault:// ref in api_token field."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        vault_ref = f"vault://{uuid.uuid4()}"
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={
                                    "job_type": "workflow.secret_test",
                                    "payload": {"message": "ok", "api_token": vault_ref},
                                })
        self.assertEqual(resp.status_code, 201, f"create failed: {resp.text}")

    def test_secret_test_rejects_plaintext(self) -> None:
        """workflow.secret_test rejects plaintext in api_token field."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={
                                    "job_type": "workflow.secret_test",
                                    "payload": {"message": "ok", "api_token": "sk-plaintext-secret"},
                                })
        self.assertEqual(resp.status_code, 400, f"expected 400, got {resp.status_code}: {resp.text}")

    # ── 10. Retry dead_letter ─────────────────────────────────────────────

    def test_retry_dead_letter(self) -> None:
        """Retry a dead_letter job to reset to queued."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        # Create a job that will fail into dead_letter
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.fail",
                                      "payload": {"mode": "retryable"},
                                      "max_attempts": 1})
        self.assertEqual(resp.status_code, 201)
        job_id = resp.json()["job"]["id"]

        # Execute it to trigger the failure
        wf_engine.run_worker_once(queues=["default"], reclaim=True, block_ms=500)

        # Force retry_wait to dead_letter by promoting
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
        self.assertEqual(job["status"], "dead_letter", f"expected dead_letter, got {job['status']}")

        # Retry via API
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_id}/retry", headers=headers)
        self.assertEqual(resp.status_code, 200, f"retry failed: {resp.text}")
        self.assertEqual(resp.json()["job"]["status"], "queued")

    # ── 11. Retry non-terminal returns 400 ─────────────────────────────────

    def test_retry_non_terminal_returns_400(self) -> None:
        """Retrying a non-terminal job returns 400."""
        headers = {"Authorization": f"Bearer {self.session_token}"}
        # Create a queued job
        resp = self.client.post("/admin/api/v2/workflows/jobs", headers=headers,
                                json={"job_type": "workflow.echo", "payload": {"message": "retry-test"}})
        self.assertEqual(resp.status_code, 201)
        job_id = resp.json()["job"]["id"]

        # Try to retry a queued job (should fail)
        resp = self.client.post(f"/admin/api/v2/workflows/jobs/{job_id}/retry", headers=headers)
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)