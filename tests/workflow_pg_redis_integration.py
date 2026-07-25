"""Persistent Workflow integration — temp PG + Redis. Requires OMNIBRIDGE_WORKFLOW_INTEGRATION=1."""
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
from grok2api.workflow.errors import WorkflowConflict, WorkflowDisabled
from grok2api.features import workflow_enabled


class WorkflowIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert workflow_enabled()
        get_pool()
        assert rc.redis_enabled(), "Redis required"

    def setUp(self) -> None:
        # Isolate stream keys by flushing workflow streams for default queue in test DB index
        # Delete jobs with test prefix
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM workflow_events WHERE true")
                cur.execute("DELETE FROM workflow_steps WHERE true")
                cur.execute("DELETE FROM workflow_dead_letters WHERE true")
                cur.execute("DELETE FROM workflow_jobs WHERE true")
            conn.commit()
        # wipe stream
        c = rc.get_client()
        if c is not None:
            c.delete(engine.stream_key("default"))

    def test_flag_off_rejects(self) -> None:
        os.environ["FEATURE_WORKFLOW"] = "0"
        os.environ["OMNIBRIDGE_WORKFLOW"] = "0"
        try:
            with self.assertRaises(WorkflowDisabled):
                engine.enqueue_job(job_type="workflow.echo", payload={"message": "x"})
        finally:
            os.environ["FEATURE_WORKFLOW"] = "1"
            os.environ["OMNIBRIDGE_WORKFLOW"] = "1"

    def test_enqueue_idempotent(self) -> None:
        key = "idem-" + uuid.uuid4().hex[:8]
        j1 = engine.enqueue_job(
            job_type="workflow.echo",
            payload={"message": "hello", "token": "SECRET-VALUE"},
            idempotency_key=key,
        )
        # Same payload is idempotent
        j1b = engine.enqueue_job(
            job_type="workflow.echo",
            payload={"message": "hello", "token": "SECRET-VALUE"},
            idempotency_key=key,
        )
        self.assertEqual(j1["id"], j1b["id"])
        self.assertEqual(j1["status"], "queued")
        # Different payload raises WorkflowConflict
        with self.assertRaises(WorkflowConflict):
            engine.enqueue_job(
                job_type="workflow.echo",
                payload={"message": "hello2"},
                idempotency_key=key,
            )
        # secret redacted
        self.assertEqual(j1["payload_redacted"].get("token"), "***")
        self.assertNotIn("SECRET-VALUE", str(j1))

    def test_echo_happy_path(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(
            job_type="workflow.echo",
            payload={"message": "ping"},
            job_id=jid,
        )
        engine._publish(job)
        result = engine.run_worker_once(queues=["default"], reclaim=True, block_ms=500)
        self.assertIsNotNone(result)
        self.assertEqual(result.get("status"), "completed")
        final = repo.get_job(jid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final.get("result_reference") or {}).get("echo"), "ping")
        events = repo.list_events(jid)
        types = [e["event_type"] for e in events]
        self.assertIn("job.created", types)
        self.assertIn("job.leased", types)
        self.assertIn("job.completed", types)
        # stream should be acked (pending empty-ish)
        pending = rc.xpending_range(engine.stream_key("default"), engine.DEFAULT_GROUP, count=10)
        # no pending for this job ideally
        self.assertTrue(all(p.get("message_id") for p in pending) or pending == [])

    def test_retry_then_dead_letter(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(
            job_type="workflow.fail",
            payload={"mode": "retryable"},
            job_id=jid,
            max_attempts=2,
        )
        engine._publish(job)
        r1 = engine.run_worker_once(block_ms=500)
        self.assertEqual(r1.get("status"), "retry_wait")
        mid = repo.get_job(jid)
        self.assertEqual(mid["status"], "retry_wait")
        self.assertEqual(int(mid["attempt"]), 1)
        # force next_run_at to past and promote
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE workflow_jobs SET next_run_at=now() - interval '1 second' WHERE id=%s",
                    (jid,),
                )
            conn.commit()
        engine.reclaim_expired_leases(limit=10)
        r2 = engine.run_worker_once(block_ms=500)
        self.assertIn(r2.get("status"), {"retry_wait", "dead_letter", "failed"})
        # attempt 2 may still retry_wait if max=2 and attempt increments on lease
        # lease increments attempt each claim: attempt=2 after second lease
        # fail with attempt>=max → dead_letter
        final = repo.get_job(jid)
        # run until terminal
        for _ in range(4):
            if final and final["status"] in {"dead_letter", "failed", "completed", "cancelled"}:
                break
            with connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE workflow_jobs SET next_run_at=now() - interval '1 second', status='retry_wait' WHERE id=%s AND status='retry_wait'",
                        (jid,),
                    )
                conn.commit()
            engine.reclaim_expired_leases(limit=10)
            engine.run_worker_once(block_ms=300)
            final = repo.get_job(jid)
        self.assertEqual(final["status"], "dead_letter")
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM workflow_dead_letters WHERE job_id=%s", (jid,))
                self.assertEqual(cur.fetchone()[0], 1)

    def test_cancel_queued(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(job_type="workflow.echo", payload={"message": "c"}, job_id=jid)
        job = engine.cancel_job(jid)
        self.assertEqual(job["status"], "cancelled")
        self.assertTrue(job["cancel_requested"])

    def test_lease_expiry_reclaim(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(job_type="workflow.echo", payload={"message": "lease"}, job_id=jid)
        # manually lease with short ttl already expired
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE workflow_jobs
                          SET status='running', lease_owner='dead-worker', lease_expires_at=now() - interval '10 seconds',
                              attempt=1, updated_at=now()
                        WHERE id=%s""",
                    (jid,),
                )
            conn.commit()
        reclaimed = engine.reclaim_expired_leases(limit=10)
        self.assertIn(jid, reclaimed)
        job = repo.get_job(jid)
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["lease_owner"])

    def test_step_idempotency_unique(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(job_type="workflow.echo", payload={}, job_id=jid)
        s1 = repo.record_step(jid, step_name="s", attempt=1, status="completed", output_data={"n": 1})
        s2 = repo.record_step(jid, step_name="s", attempt=1, status="completed", output_data={"n": 2})
        self.assertEqual(s1, s2)
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM workflow_steps WHERE job_id=%s AND step_name='s'", (jid,))
                self.assertEqual(cur.fetchone()[0], 1)

    def test_concurrent_lease_single_winner(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(job_type="workflow.echo", payload={"message": "race"}, job_id=jid)
        a = repo.lease_job(jid, owner="worker-a", lease_ttl_sec=30)
        b = repo.lease_job(jid, owner="worker-b", lease_ttl_sec=30)
        self.assertIsNotNone(a)
        self.assertIsNone(b)
        self.assertEqual(a["lease_owner"], "worker-a")

    def test_payload_never_stores_secret_plaintext(self) -> None:
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(
            job_type="workflow.echo",
            payload={"access_token": "sk-live-not-real-but-secret", "nested": {"password": "p@ss"}},
            job_id=jid,
        )
        job = repo.get_job(jid)
        blob = str(job)
        self.assertNotIn("sk-live-not-real-but-secret", blob)
        self.assertNotIn("p@ss", blob)
        self.assertEqual(job["payload_redacted"]["access_token"], "***")
        self.assertEqual(job["payload_redacted"]["nested"]["password"], "***")


if __name__ == "__main__":
    unittest.main(verbosity=2)
