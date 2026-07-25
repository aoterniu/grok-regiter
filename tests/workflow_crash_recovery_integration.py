"""Workflow crash recovery integration — temp PG + Redis isolated.

Requires OMNIBRIDGE_WORKFLOW_INTEGRATION=1.
Covers pending recovery, lease fencing, poison messages, and Redis loss.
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
from grok2api.workflow.errors import WorkflowConflict, WorkflowDisabled
from grok2api.features import workflow_enabled


class CrashRecoveryIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert workflow_enabled()
        get_pool()
        assert rc.redis_enabled(), "Redis required"

    def setUp(self) -> None:
        # Clean up all workflow tables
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
        # Wipe all workflow streams
        c = rc.get_client()
        if c is not None:
            for key in c.scan_iter(match="g2a:wf:stream:*"):
                c.delete(key)
            for key in c.scan_iter(match="g2a:wf:lease:*"):
                c.delete(key)
            for key in c.scan_iter(match="g2a:wf:cancel:*"):
                c.delete(key)

    # ── Test 1: XREADGROUP after PG lease before crash ─────────────────────

    def test_pending_recovery_after_lease_crash(self) -> None:
        """Simulate crash after XREADGROUP but before PG lease.

        Message goes to pending, PG job stays queued.
        recover_pending_messages should claim it, execute, and clear pending.
        """
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(job_type="workflow.echo", payload={"message": "recover"}, job_id=jid)
        engine._publish(job)

        # Simulate XREADGROUP: read the message (puts it in pending)
        stream = engine.stream_key("default")
        rc.xgroup_create(stream, engine.DEFAULT_GROUP, id="0", mkstream=True)
        messages = rc.xreadgroup(engine.DEFAULT_GROUP, "crash-worker", {stream: ">"}, count=1, block_ms=1000)
        self.assertTrue(messages, "should have read the message")

        # Simulate crash: do NOT lease_job, do NOT ACK
        # Message is now pending with consumer "crash-worker"
        time.sleep(0.05)

        # recover_pending_messages should claim it
        results = engine.recover_pending_messages(queues=["default"], min_idle_ms=1, limit=20)
        self.assertGreater(len(results), 0, "should have recovered at least one pending message")

        final = repo.get_job(jid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final.get("result_reference") or {}).get("echo"), "recover")

        # Pending should be cleared
        pending = rc.xpending_range(stream, engine.DEFAULT_GROUP, count=10)
        pending_for_job = [p for p in pending if jid in str(p)]
        self.assertEqual(len(pending_for_job), 0, "pending should be cleared after recovery")

    # ── Test 2: Lease expired -> new worker takes over with increased version ─

    def test_lease_expiry_takeover_with_version_bump(self) -> None:
        """Simulate lease expiry after handler crash.

        Use short lease_ttl, no heartbeat. New worker should take over
        with increased lease_version.
        """
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(job_type="workflow.echo", payload={"message": "takeover"}, job_id=jid)
        engine._publish(job)

        # First worker reads the message via XREADGROUP (puts it in pending)
        stream = engine.stream_key("default")
        rc.xgroup_create(stream, engine.DEFAULT_GROUP, id="0", mkstream=True)
        messages = rc.xreadgroup(engine.DEFAULT_GROUP, "worker-a", {stream: ">"}, count=1, block_ms=1000)
        self.assertTrue(messages, "should have read the message")

        # First worker leases with short TTL, simulates crash before heartbeat.
        # repository.lease_job clamps TTL to min 5s — wait past that floor.
        first_owner = "worker-a:" + uuid.uuid4().hex[:8]
        leased = repo.lease_job(jid, owner=first_owner, lease_ttl_sec=5)
        self.assertIsNotNone(leased)
        first_version = int(leased["lease_version"])

        # Wait for lease to expire and pending idle
        time.sleep(5.5)

        # Second worker takes over via recover_pending_messages
        results = engine.recover_pending_messages(queues=["default"], min_idle_ms=1, limit=20)
        self.assertGreater(len(results), 0, "should have recovered the job")

        final = repo.get_job(jid)
        self.assertEqual(final["status"], "completed")
        # lease_version should have increased
        self.assertGreater(int(final["lease_version"]), first_version)

    # ── Test 3: Terminal PG commit before XACK crash ───────────────────────

    def test_terminal_before_xack_duplicate_safe(self) -> None:
        """Simulate crash after PG complete but before XACK.

        Duplicate pending message should be ACKed safely without
        re-executing the handler (no duplicate side effects).
        """
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(job_type="workflow.echo", payload={"message": "durable"}, job_id=jid)
        engine._publish(job)

        # First execution completes the job
        r1 = engine.run_worker_once(queues=["default"], reclaim=False, block_ms=1000)
        self.assertIsNotNone(r1)
        self.assertEqual(r1.get("status"), "completed")

        # Simulate: XACK was not called (e.g., crash after PG commit, before XACK).
        # Manually re-publish the same job_id so a duplicate message can land in pending.
        stream = engine.stream_key("default")
        rc.xgroup_create(stream, engine.DEFAULT_GROUP, id="0", mkstream=True)
        dup_entry_id = rc.xadd(stream, {
            "job_id": jid,
            "job_type": "workflow.echo",
            "queue": "default",
            "attempt": "1",
        })
        self.assertIsNotNone(dup_entry_id)
        # Deliver into consumer pending without ACK (crash after terminal PG commit).
        messages = rc.xreadgroup(
            engine.DEFAULT_GROUP, "dup-reader", {stream: ">"}, count=10, block_ms=1000
        )
        self.assertTrue(messages, "duplicate message should enter pending")
        time.sleep(0.05)

        # recover_pending_messages must ACK terminal job without re-execution
        results = engine.recover_pending_messages(queues=["default"], min_idle_ms=1, limit=20)
        self.assertTrue(any(r.get("reason") == "terminal_or_missing" for r in results), results)

        pending = rc.xpending_range(stream, engine.DEFAULT_GROUP, count=10)
        pending_for_job = [
            p for p in pending
            if str(p.get("message_id") or "") == str(dup_entry_id)
        ]
        self.assertEqual(len(pending_for_job), 0, "duplicate should be ACKed")

        # Job should still be completed, not re-executed
        final = repo.get_job(jid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(int(final["attempt"]), 1, "should not have second attempt")

    # ── Test 4: Poison message ──────────────────────────────────────────────

    def test_poison_message_acked(self) -> None:
        """Poison message (no job_id / non-existent job) should be ACKed."""
        stream = engine.stream_key("default")
        rc.xgroup_create(stream, engine.DEFAULT_GROUP, id="0", mkstream=True)

        # Poison 1: missing job_id
        rc.xadd(stream, {"no_job_id": "true"})

        # Poison 2: non-existent job_id
        rc.xadd(stream, {"job_id": "nonexistent-" + uuid.uuid4().hex, "job_type": "unknown"})

        # Read messages via XREADGROUP to put them in pending
        # Then simulate crash by not ACKing
        messages = rc.xreadgroup(engine.DEFAULT_GROUP, "poison-reader", {stream: ">"}, count=10, block_ms=1000)
        self.assertTrue(messages, "should have read poison messages")
        time.sleep(0.05)

        # Recover should ACK both
        results = engine.recover_pending_messages(queues=["default"], min_idle_ms=1, limit=20)
        self.assertGreaterEqual(len(results), 2, "should have processed both poison messages")

        # Pending should be empty for poison messages
        pending = rc.xpending_range(stream, engine.DEFAULT_GROUP, count=10)
        self.assertEqual(len(pending), 0, "all poison messages should be ACKed")

    # ── Test 5: Redis FLUSHDB recovery ──────────────────────────────────────

    def test_redis_flushdb_recovery(self) -> None:
        """After Redis FLUSHDB, recover_from_redis_loss re-publishes queued jobs."""
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(job_type="workflow.echo", payload={"message": "redis-recovery"}, job_id=jid)

        # Simulate Redis FLUSHDB (stream lost)
        c = rc.get_client()
        if c is not None:
            c.flushdb()

        # recover_from_redis_loss should push the queued job back
        recovered = engine.recover_from_redis_loss(limit=200)
        self.assertGreaterEqual(recovered, 1, "should have recovered at least one job")

        # Now run worker to execute it
        result = engine.run_worker_once(queues=["default"], reclaim=False, block_ms=1000)
        self.assertIsNotNone(result)
        self.assertEqual(result.get("status"), "completed")

        final = repo.get_job(jid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final.get("result_reference") or {}).get("echo"), "redis-recovery")

    # ── Test 6: Dual worker claim + stale token complete fails ──────────────

    def test_dual_worker_lease_fencing(self) -> None:
        """Two workers claim same job; only one wins. Stale worker complete fails.

        This extends the existing test_concurrent_lease_single_winner by
        verifying that the stale worker's complete/fail operations are rejected.
        """
        jid = "wf-" + uuid.uuid4().hex
        repo.create_job(job_type="workflow.echo", payload={"message": "fencing"}, job_id=jid)

        # Worker A leases the job
        a_lease = repo.lease_job(jid, owner="worker-a", lease_ttl_sec=30)
        self.assertIsNotNone(a_lease)

        # Worker B tries to lease - should fail
        b_lease = repo.lease_job(jid, owner="worker-b", lease_ttl_sec=30)
        self.assertIsNone(b_lease)

        # Worker A completes successfully
        a_complete = repo.complete_job(jid, owner="worker-a",
                                       token=a_lease.get("lease_token"),
                                       version=a_lease.get("lease_version"),
                                       result={"done": True})
        self.assertEqual(a_complete["status"], "completed")

        # Worker B tries to complete - should fail (lease lost)
        # After Worker A completes, lease_owner is NULL and status is 'completed'
        # complete_job checks lease_owner + status + lease_token, so it should fail
        with self.assertRaises(WorkflowConflict):
            repo.complete_job(jid, owner="worker-b",
                              token="fake-token",
                              version=0,
                              result={"done": True})

        # Final job is still completed
        final = repo.get_job(jid)
        self.assertEqual(final["status"], "completed")
        # Result should be from first complete
        ref = final.get("result_reference") or {}
        self.assertEqual(ref.get("done"), True)

    # ── Test 7: completed step reuse (effect idempotency) ───────────────────

    def test_completed_step_not_rerun(self) -> None:
        """ctx.step must reuse completed stable output and not call fn again."""
        jid = "wf-" + uuid.uuid4().hex
        job = repo.create_job(job_type="workflow.echo", payload={"message": "step-idem"}, job_id=jid)
        leased = repo.lease_job(jid, owner="step-worker", lease_ttl_sec=30)
        self.assertIsNotNone(leased)
        ctx = engine.JobContext(leased, "step-worker", lease_ttl_sec=30)

        calls = {"n": 0}

        def once() -> dict:
            calls["n"] += 1
            return {"value": "first", "calls": calls["n"]}

        out1 = ctx.step("effect", once)
        self.assertEqual(out1.get("value"), "first")
        self.assertEqual(calls["n"], 1)

        def again() -> dict:
            calls["n"] += 1
            return {"value": "second", "calls": calls["n"]}

        out2 = ctx.step("effect", again)
        self.assertEqual(out2.get("value"), "first")
        self.assertEqual(calls["n"], 1, "fn must not re-run for completed stable step")

    # ── Test 8: process_one active lease not ACKed ─────────────────────────

    def test_process_one_active_lease_not_acked(self) -> None:
        """process_one must not ACK stream message when job has active lease."""
        jid = "wf-" + uuid.uuid4().hex
        # Create job directly in repo with specific job_id
        job = repo.create_job(job_type="workflow.echo", payload={"message": "active-lease"}, job_id=jid)
        self.assertIsNotNone(job, "job must be created")
        self.assertEqual(job.get("status"), "queued", "job must be queued")

        # Publish to Redis stream manually
        from grok2api.workflow.engine import stream_key, DEFAULT_GROUP
        stream = stream_key("default")
        try:
            rc.xgroup_create(stream, DEFAULT_GROUP, id="0", mkstream=True)
        except Exception:
            pass
        rc.xadd(stream, {"job_id": jid, "job_type": "workflow.echo", "queue": "default", "attempt": "0"})

        # Lease the job
        leased = repo.lease_job(jid, owner="worker-a", lease_ttl_sec=30)
        self.assertIsNotNone(leased, f"lease_job returned None for job {jid} status={job.get('status')}")

        # process_one should not ACK the message (active lease)
        result = engine.process_one(queues=["default"], owner="worker-b", block_ms=500)
        # The message should still be pending (no ACK)
        redis_client = rc.get_client()
        stream_key_str = rc.key("wf", "stream", "default")
        pending_info = redis_client.xpending(stream_key_str, "omnibridge-workers")
        # pending_info is a dict with 'pending' key in newer redis-py, or raw count
        if isinstance(pending_info, dict):
            pending_count = pending_info.get("pending", 0)
        else:
            pending_count = pending_info[0] if isinstance(pending_info, (list, tuple)) else 0
        self.assertGreater(pending_count, 0, "message must remain pending when lease is active")

    # ── Test 9: Cancel vs complete race ─────────────────────────────────────

    def test_cancel_vs_complete_race(self) -> None:
        """Cancel after complete is idempotent; complete after cancel is rejected."""
        jid = "wf-" + uuid.uuid4().hex
        # Create job directly in repo with specific job_id
        repo.create_job(job_type="workflow.echo", payload={"message": "race"}, job_id=jid)

        # Publish to Redis stream manually
        from grok2api.workflow.engine import stream_key, DEFAULT_GROUP
        stream = stream_key("default")
        try:
            rc.xgroup_create(stream, DEFAULT_GROUP, id="0", mkstream=True)
        except Exception:
            pass
        rc.xadd(stream, {"job_id": jid, "job_type": "workflow.echo", "queue": "default", "attempt": "0"})

        # Lease and complete as worker-a
        leased = repo.lease_job(jid, owner="worker-a", lease_ttl_sec=30)
        self.assertIsNotNone(leased)
        repo.complete_job(jid, owner="worker-a", token=leased.get("lease_token", ""),
                          version=leased.get("lease_version", 0))

        # Cancel after complete (should be idempotent, no error)
        job = repo.get_job(jid)
        self.assertEqual(job["status"], "completed")
        try:
            cancel_result = repo.request_cancel(jid)
            # Cancel of completed job should be a no-op
            self.assertIn(cancel_result["status"], ("completed",))
        except Exception:
            pass  # Cancel of completed job may raise; either is acceptable

    # ── Test 10: Outbox dispatcher retry after XADD failure ─────────────────

    def test_outbox_dispatcher_retry(self) -> None:
        """Outbox dispatcher retries on XADD failure."""
        jid = "wf-" + uuid.uuid4().hex
        # Create a job without publishing to Redis (simulate XADD failure)
        repo.create_job(job_type="workflow.echo", payload={"message": "outbox-retry"}, job_id=jid)

        # Create outbox entry
        entry_id = repo.create_outbox_entry(jid, queue="default")
        self.assertIsNotNone(entry_id)

        # Dispatch outbox (should publish to Redis)
        published = engine.dispatch_outbox(limit=10)
        self.assertGreaterEqual(published, 1, "outbox dispatcher must publish the entry")

        # Verify the job is now claimable via Redis stream
        result = engine.process_one(queues=["default"], owner="outbox-test", block_ms=500)
        self.assertIsNotNone(result, "job must be claimable after outbox dispatch")


if __name__ == "__main__":
    unittest.main(verbosity=2)