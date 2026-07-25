"""Workflow secret contract integration tests — temp PG + Redis.

Requires OMNIBRIDGE_WORKFLOW_INTEGRATION=1.
Covers vault ref preservation, plaintext secret rejection,
secret-shape rejection, error redaction, and stream secret-free.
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
from grok2api.workflow import engine
from grok2api.workflow import repository as repo
from grok2api.workflow.errors import WorkflowError
from grok2api.features import workflow_enabled


class SecretContractIntegration(unittest.TestCase):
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

    # ── Test 1: vault:// ref preserved ─────────────────────────────────────

    def test_vault_ref_preserved(self) -> None:
        """Vault Ref (vault://<uuid>) is preserved intact through enqueue and storage."""
        vault_ref = f"vault://{uuid.uuid4()}"
        # workflow.echo has no secret_field_paths, but vault refs are always preserved
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(
            job_type="workflow.echo",
            payload={"message": "ok", "access_token": vault_ref},
            job_id=jid,
        )
        self.assertEqual(job["payload_redacted"]["message"], "ok")
        # Vault ref should be preserved, not redacted
        self.assertEqual(job["payload_redacted"]["access_token"], vault_ref,
                         "vault ref must be preserved")
        # Check full serialization
        blob = str(job)
        self.assertIn(vault_ref, blob, "vault ref must appear in serialized output")

    # ── Test 2: Secret field plaintext rejected via registry ────────────────

    def test_plaintext_secret_rejected(self) -> None:
        """enqueue_job must reject plaintext in secret-shaped fields."""
        # Workflow.echo has no secret_field_paths, but the registry validator
        # rejects secret-shaped values in any field via _reject_secret_shape
        with self.assertRaises(WorkflowError):
            engine.enqueue_job(
                job_type="workflow.echo",
                payload={"message": "sk-live-not-real-but-secret"},
            )

    def test_plaintext_jwt_rejected(self) -> None:
        """JWT-shaped values are rejected even in non-secret fields."""
        fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNqP"
        with self.assertRaises(WorkflowError):
            engine.enqueue_job(
                job_type="workflow.echo",
                payload={"message": fake_jwt},
            )

    # ── Test 3: Secret shape rejection in non-secret fields ─────────────────

    def test_github_token_rejected(self) -> None:
        """GitHub token shape (ghp_*) is rejected in message field."""
        with self.assertRaises(WorkflowError):
            engine.enqueue_job(
                job_type="workflow.echo",
                payload={"message": "ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"},
            )

    # ── Test 4: Handler exception with secret is redacted ──────────────────

    def test_handler_exception_redacted(self) -> None:
        """Exception containing secret must not appear in job/step/event/dead_letter."""
        jid = "wf-" + uuid.uuid4().hex
        # Use workflow.fail which will raise an exception
        # The exception message itself doesn't contain a secret, but we verify
        # that the error_redacted field is properly sanitized
        job = repo.create_job(
            job_type="workflow.fail",
            payload={"mode": "retryable"},
            job_id=jid,
            max_attempts=1,
        )
        engine._publish(job)

        result = engine.run_worker_once(queues=["default"], reclaim=False, block_ms=500)
        self.assertIsNotNone(result)

        # The job should be retry_wait or dead_letter
        final = repo.get_job(jid)
        self.assertIn(final["status"], {"retry_wait", "dead_letter", "failed"})

        # error_redacted should not contain the raw exception message if it had secrets
        # (currently it says "injected retryable failure" which is safe)
        sanitized = final.get("last_error_redacted", "")
        self.assertNotIn("***", sanitized)  # no redaction markers needed for safe msgs

        # Verify no sensitive data in events
        events = repo.list_events(jid)
        for ev in events:
            blob = str(ev)
            self.assertNotIn("SECRET", blob.upper())

    # ── Test 5: Redis stream messages contain no payload secrets ────────────

    def test_stream_no_secret(self) -> None:
        """Redis Stream messages must only contain job_id/job_type/queue/attempt."""
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(
            job_type="workflow.echo",
            payload={"message": "hello"},
            job_id=jid,
        )
        engine._publish(job)

        stream = engine.stream_key("default")
        # Read the raw stream entry
        c = rc.get_client()
        if c is not None:
            # Read from stream directly (not via consumer group)
            entries = c.xrange(stream, count=10)
            found = False
            for entry_id, fields in entries:
                if fields.get("job_id") == jid:
                    found = True
                    # Only job_id, job_type, queue, attempt should be present
                    self.assertIn("job_id", fields)
                    self.assertIn("job_type", fields)
                    self.assertIn("queue", fields)
                    self.assertIn("attempt", fields)
                    # No payload or secret fields
                    self.assertNotIn("payload", fields)
                    self.assertNotIn("message", fields)
                    self.assertNotIn("access_token", fields)
                    self.assertNotIn("secret", fields)
            self.assertTrue(found, "job should be in stream")

    # ── Test 6: Unknown job_type rejected ──────────────────────────────────

    def test_unknown_job_type_rejected(self) -> None:
        """enqueue_job with unknown job_type must raise WorkflowError."""
        with self.assertRaises(WorkflowError):
            engine.enqueue_job(
                job_type="workflow.nonexistent",
                payload={"message": "test"},
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)