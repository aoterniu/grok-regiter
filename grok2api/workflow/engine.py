"""Workflow engine: enqueue, worker loop, reclaim, handlers, outbox dispatcher."""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import signal
import threading
import time
from typing import Any, Callable

from grok2api.features import workflow_enabled
from grok2api.store import redis_client as rc
from grok2api.workflow import repository as repo
from grok2api.workflow.errors import (
    WorkflowCancelled,
    WorkflowDisabled,
    WorkflowError,
    WorkflowNotFound,
    WorkflowRetryable,
)
from grok2api.workflow.redaction import redact_payload, redact_error

log = logging.getLogger("grok2api.workflow")

Handler = Callable[[dict[str, Any], "JobContext"], dict[str, Any] | None]

_HANDLERS: dict[str, Handler] = {}
DEFAULT_GROUP = "omnibridge-workers"
DEFAULT_LEASE_TTL = 60
_HEARTBEAT_INTERVAL = max(5, DEFAULT_LEASE_TTL // 3)


class LeaseLost(WorkflowError):
    """Raised when heartbeat fails — lease was taken by another worker."""
    def __init__(self):
        super().__init__("lease_lost", "workflow lease lost")


class JobContext:
    def __init__(self, job: dict[str, Any], owner: str, lease_ttl_sec: int = DEFAULT_LEASE_TTL):
        self.job = job
        self.owner = owner
        self.lease_ttl_sec = lease_ttl_sec
        self.job_id = str(job["id"])
        self._lease_lost = False
        self._lease_token = job.get("lease_token") or ""
        self._lease_version = int(job.get("lease_version") or 0)

    def heartbeat(self) -> bool:
        if self._lease_lost:
            return False
        ok = repo.heartbeat(
            self.job_id, owner=self.owner,
            token=self._lease_token or None,
            version=self._lease_version or None,
            lease_ttl_sec=self.lease_ttl_sec,
        )
        if not ok:
            self._lease_lost = True
            log.warning("job %s lease lost (heartbeat failed)", self.job_id)
            return False
        # best-effort redis lease mirror
        try:
            rc.set_ex(rc.key("wf", "lease", self.job_id), self.owner, self.lease_ttl_sec)
        except Exception:
            pass
        return ok

    def check_cancel(self) -> None:
        if self._lease_lost:
            raise LeaseLost()
        fresh = repo.get_job(self.job_id)
        if fresh and (fresh.get("cancel_requested") or fresh.get("status") in {"cancelled", "cancel_requested"}):
            raise WorkflowCancelled()

    def step(self, name: str, fn: Callable[[], dict[str, Any] | None]) -> dict[str, Any] | None:
        self.check_cancel()
        self.heartbeat()
        attempt = int(self.job.get("attempt") or 1)
        stable_key = f"{self.job_id}:{name}"
        # Check if stable step already completed (effect idempotency)
        try:
            from grok2api.workflow.repository import find_completed_step
            cached = find_completed_step(self.job_id, stable_key)
            if cached is not None:
                return cached
        except Exception:
            pass
        repo.mark_running(self.job_id, owner=self.owner, step=name,
                          token=self._lease_token or None, version=self._lease_version or None)
        repo.record_step(
            self.job_id, step_name=name, attempt=attempt, status="running",
            stable_key=stable_key,
        )
        try:
            out = fn() or {}
            repo.record_step(
                self.job_id, step_name=name, attempt=attempt, status="completed",
                output_data=out if isinstance(out, dict) else {"result": out},
                stable_key=stable_key,
            )
            return out if isinstance(out, dict) else {"result": out}
        except WorkflowCancelled:
            repo.record_step(self.job_id, step_name=name, attempt=attempt, status="cancelled")
            raise
        except LeaseLost:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None) or type(exc).__name__
            repo.record_step(
                self.job_id, step_name=name, attempt=attempt, status="failed",
                error_code=str(code)[:80], error_redacted=str(exc)[:500],
                stable_key=stable_key,
            )
            raise


def register_handler(job_type: str, handler: Handler) -> None:
    _HANDLERS[str(job_type)] = handler


def _require_enabled() -> None:
    if not workflow_enabled():
        raise WorkflowDisabled()


def stream_key(queue: str) -> str:
    return rc.key("wf", "stream", queue)


def _publish(job: dict[str, Any]) -> str | None:
    """Publish job to Redis Stream via outbox."""
    stream = stream_key(str(job["queue"]))
    try:
        rc.xgroup_create(stream, DEFAULT_GROUP, id="0", mkstream=True)
    except Exception as exc:
        log.warning("workflow stream group ensure failed: %s", type(exc).__name__)
    return rc.xadd(
        stream,
        {
            "job_id": job["id"],
            "job_type": job["job_type"],
            "queue": job["queue"],
            "attempt": str(job.get("attempt") or 0),
        },
    )


def enqueue_job(
    *,
    job_type: str,
    payload: dict[str, Any] | None = None,
    queue: str = "default",
    priority: int = 100,
    idempotency_key: str | None = None,
    owner_user_id: str | None = None,
    project_id: str | None = None,
    max_attempts: int = 5,
) -> dict[str, Any]:
    """Create job and enqueue via transactional outbox.

    Validates payload against the Handler Schema Registry before creating.
    Unknown job_type or invalid payload raises WorkflowError.
    """
    _require_enabled()
    # Validate via registry (rejects unknown job_type, plaintext secrets, etc.)
    try:
        from grok2api.workflow.registry import validate_payload
        validated = validate_payload(job_type, payload)
    except WorkflowError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        raise WorkflowError(code, str(exc)) from exc

    job = repo.create_job(
        job_type=job_type,
        queue=queue,
        payload=validated,
        priority=priority,
        idempotency_key=idempotency_key,
        owner_user_id=owner_user_id,
        project_id=project_id,
        max_attempts=max_attempts,
    )
    if job.get("status") == "queued":
        # Create outbox entry in same transaction is done in repository
        # Publish to Redis (best-effort; outbox recovery handles failures)
        _publish(job)
    return job


def get_job(job_id: str) -> dict[str, Any] | None:
    _require_enabled()
    return repo.get_job(job_id)


def list_jobs(
    *,
    status: str | None = None,
    project_id: str | None = None,
    project_ids: list[str] | None = None,
    owner_user_id: str | None = None,
    job_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List workflow jobs with optional scope filtering."""
    _require_enabled()
    return repo.list_jobs(status=status, project_id=project_id,
                          project_ids=project_ids,
                          owner_user_id=owner_user_id, job_type=job_type,
                          limit=limit, offset=offset)


def count_jobs(
    *,
    status: str | None = None,
    project_id: str | None = None,
    project_ids: list[str] | None = None,
    owner_user_id: str | None = None,
    job_type: str | None = None,
) -> int:
    """Count workflow jobs with the same scope filtering."""
    _require_enabled()
    return repo.count_jobs(status=status, project_id=project_id,
                           project_ids=project_ids,
                           owner_user_id=owner_user_id, job_type=job_type)


def retry_job(job_id: str) -> dict[str, Any] | None:
    """Retry a terminal/dead_letter job."""
    _require_enabled()
    return repo.retry_job(job_id)


def cancel_job(job_id: str) -> dict[str, Any]:
    _require_enabled()
    job = repo.request_cancel(job_id)
    try:
        rc.set_ex(rc.key("wf", "cancel", job_id), "1", 3600)
    except Exception:
        pass
    return job


def heartbeat(job_id: str, *, owner: str, lease_ttl_sec: int = DEFAULT_LEASE_TTL) -> bool:
    _require_enabled()
    return repo.heartbeat(job_id, owner=owner, lease_ttl_sec=lease_ttl_sec)


def reclaim_expired_leases(*, limit: int = 50) -> list[str]:
    """Reclaim expired leases and promote retry-ready jobs."""
    _require_enabled()
    ready = repo.promote_retry_ready(limit=limit)
    for jid in ready:
        job = repo.get_job(jid)
        if job and job.get("status") == "queued":
            _publish(job)
    reclaimed = repo.reclaim_expired(limit=limit)
    for jid in reclaimed:
        job = repo.get_job(jid)
        if job and job.get("status") == "queued":
            _publish(job)
    return list(dict.fromkeys([*ready, *reclaimed]))


def dispatch_outbox(*, limit: int = 20) -> int:
    """Dispatch pending outbox entries to Redis Streams."""
    _require_enabled()
    if not rc.redis_enabled():
        return 0
    entries = repo.claim_outbox(limit=limit)
    published = 0
    for entry in entries:
        try:
            job = repo.get_job(entry["job_id"])
            if not job:
                repo.mark_outbox_failed(entry["id"], "job_not_found")
                continue
            sid = _publish(job)
            if sid:
                repo.mark_outbox_published(entry["id"], sid)
                published += 1
            else:
                repo.mark_outbox_failed(entry["id"], "publish_failed")
        except Exception as exc:
            log.warning("outbox dispatch failed for %s: %s", entry["id"], exc)
            repo.mark_outbox_failed(entry["id"], type(exc).__name__)
    return published


def recover_from_redis_loss(*, limit: int = 200) -> int:
    """Recover queued jobs from PG after Redis loss."""
    _require_enabled()
    if not rc.redis_enabled():
        return 0
    jobs = repo.list_queued_jobs_for_recovery(limit=limit)
    recovered = 0
    for job in jobs:
        try:
            sid = _publish(job)
            if sid:
                recovered += 1
        except Exception:
            pass
    return recovered


def recover_pending_messages(
    *,
    queues: list[str] | None = None,
    owner: str | None = None,
    min_idle_ms: int = 30000,
    limit: int = 20,
    lease_ttl_sec: int = DEFAULT_LEASE_TTL,
) -> list[dict[str, Any]]:
    """Claim idle pending Redis Stream messages and execute or discard them.

    Each pending message is processed per protocol:
    1. Read job_id from fields
    2. No job_id / job doesn't exist / terminal -> XACK discard
    3. Job has active non-expired lease -> skip (don't steal)
    4. Job is queued/due/lease expired -> lease_job + _execute_leased
    5. Lease failed -> only ACK if terminal
    """
    _require_enabled()
    if not rc.redis_enabled():
        return []
    owner = owner or repo.new_worker_owner()
    queues = queues or ["default"]
    results: list[dict[str, Any]] = []

    for q in queues:
        sk = stream_key(q)
        try:
            rc.xgroup_create(sk, DEFAULT_GROUP, id="0", mkstream=True)
        except Exception:
            pass
        # Use xautoclaim to get idle pending messages
        claimed = rc.xautoclaim(sk, DEFAULT_GROUP, owner, min_idle_ms=min_idle_ms, count=limit)
        if not claimed:
            continue

        for entry_id, fields in claimed:
            job_id = fields.get("job_id", "").strip()
            if not job_id:
                # No job_id -> ACK and discard
                rc.xack(sk, DEFAULT_GROUP, entry_id)
                results.append({"skipped": True, "reason": "missing_job_id", "entry_id": entry_id})
                continue

            job = repo.get_job(job_id)
            if job is None or job.get("status") in repo.TERMINAL:
                # Job doesn't exist or is terminal -> ACK and discard
                rc.xack(sk, DEFAULT_GROUP, entry_id)
                results.append({"skipped": True, "reason": "terminal_or_missing", "job_id": job_id, "entry_id": entry_id})
                continue

            # Check if job has active non-expired lease
            status = job.get("status", "")
            lease_exp = job.get("lease_expires_at")
            if status in repo.ACTIVE_LEASE and lease_exp is not None:
                try:
                    if isinstance(lease_exp, str):
                        from datetime import datetime, timezone
                        lease_dt = datetime.fromisoformat(lease_exp.replace("Z", "+00:00"))
                    else:
                        lease_dt = lease_exp
                    if lease_dt > repo._now():
                        # Active lease, don't steal
                        results.append({"skipped": True, "reason": "active_lease", "job_id": job_id, "entry_id": entry_id})
                        continue
                except Exception:
                    pass

            # Job is queued/due/lease expired -> try to lease
            leased_job = repo.lease_job(job_id, owner=owner, lease_ttl_sec=lease_ttl_sec)
            if leased_job is None:
                # Lease failed (someone else got it)
                job = repo.get_job(job_id)
                if job and job.get("status") in repo.TERMINAL:
                    rc.xack(sk, DEFAULT_GROUP, entry_id)
                    results.append({"skipped": True, "reason": "lease_lost_terminal", "job_id": job_id, "entry_id": entry_id})
                else:
                    results.append({"skipped": True, "reason": "lease_lost", "job_id": job_id, "entry_id": entry_id})
                continue

            # Execute via shared path (auto-heartbeat + terminal fencing + XACK)
            try:
                result = _execute_leased(
                    leased_job,
                    owner=owner,
                    lease_ttl_sec=lease_ttl_sec,
                    stream_name=sk,
                    entry_id=entry_id,
                )
                results.append(result)
            except Exception as exc:
                code = getattr(exc, "code", None) or type(exc).__name__
                log.warning("recover_pending job %s error: %s", job_id, code)
                results.append({"job_id": job_id, "status": "error", "error_code": str(code)[:80]})

    return results


def process_one(
    *,
    queues: list[str] | None = None,
    owner: str | None = None,
    lease_ttl_sec: int = DEFAULT_LEASE_TTL,
    block_ms: int = 200,
) -> dict[str, Any] | None:
    """Claim and execute at most one job."""
    _require_enabled()
    if not rc.redis_enabled():
        raise WorkflowError("redis_required", "Redis is required for workflow workers")
    owner = owner or repo.new_worker_owner()
    queues = queues or ["default"]
    streams: dict[str, str] = {}
    for q in queues:
        sk = stream_key(q)
        try:
            rc.xgroup_create(sk, DEFAULT_GROUP, id="0", mkstream=True)
        except Exception:
            pass
        streams[sk] = ">"
    messages = rc.xreadgroup(DEFAULT_GROUP, owner, streams, count=1, block_ms=block_ms)
    if not messages:
        return None
    stream_name, entries = messages[0]
    if not entries:
        return None
    entry_id, fields = entries[0]
    job_id = fields.get("job_id")
    if not job_id:
        rc.xack(stream_name, DEFAULT_GROUP, entry_id)
        return {"skipped": True, "reason": "missing_job_id"}
    job = repo.lease_job(job_id, owner=owner, lease_ttl_sec=lease_ttl_sec, stream_id=entry_id)
    if not job:
        # Only ACK if job is terminal or missing; otherwise keep pending
        # for outbox/recovery to re-deliver.
        j = repo.get_job(job_id)
        if j is None or j.get("status") in repo.TERMINAL:
            rc.xack(stream_name, DEFAULT_GROUP, entry_id)
            return {"skipped": True, "job_id": job_id, "reason": "lease_lost_terminal"}
        return {"skipped": True, "job_id": job_id, "reason": "lease_lost_active"}
    return _execute_leased(job, owner=owner, lease_ttl_sec=lease_ttl_sec,
                           stream_name=stream_name, entry_id=entry_id)


def _execute_leased(
    job: dict[str, Any],
    *,
    owner: str,
    lease_ttl_sec: int,
    stream_name: str,
    entry_id: str,
) -> dict[str, Any]:
    job_id = str(job["id"])
    job_type = str(job["job_type"])
    ctx = JobContext(job, owner, lease_ttl_sec=lease_ttl_sec)
    # Start auto heartbeat via threading.Timer (works in sync worker)
    _hb_timer = [None]
    _hb_stop = [False]

    def _hb_loop():
        if _hb_stop[0] or ctx._lease_lost:
            return
        try:
            ctx.heartbeat()
        except Exception:
            pass
        if not _hb_stop[0] and not ctx._lease_lost:
            _hb_timer[0] = threading.Timer(_HEARTBEAT_INTERVAL, _hb_loop)
            _hb_timer[0].daemon = True
            _hb_timer[0].start()

    _hb_timer[0] = threading.Timer(_HEARTBEAT_INTERVAL, _hb_loop)
    _hb_timer[0].daemon = True
    _hb_timer[0].start()

    def _stop_hb():
        _hb_stop[0] = True
        if _hb_timer[0] is not None:
            _hb_timer[0].cancel()

    try:
        if job.get("cancel_requested"):
            finished = repo.finalize_cancel_if_requested(
                job_id, owner=owner,
                token=ctx._lease_token or None,
                version=ctx._lease_version or None,
            )
            rc.xack(stream_name, DEFAULT_GROUP, entry_id)
            return {"job_id": job_id, "status": (finished or {}).get("status", "cancelled")}

        # Look up handler from registry (no circular import since registry
        # no longer imports from engine._HANDLERS)
        from grok2api.workflow.registry import get_spec
        spec = get_spec(job_type)
        if spec is None or spec.handler is None:
            raise WorkflowError("unknown_job_type", f"no handler for {job_type}")
        handler = spec.handler

        repo.mark_running(job_id, owner=owner, step="handler",
                          token=ctx._lease_token or None,
                          version=ctx._lease_version or None)
        result = handler(job, ctx) or {}

        # Check cancel mid-run
        j = repo.get_job(job_id)
        if j and j.get("cancel_requested"):
            finished = repo.finalize_cancel_if_requested(
                job_id, owner=owner,
                token=ctx._lease_token or None,
                version=ctx._lease_version or None,
            )
            rc.xack(stream_name, DEFAULT_GROUP, entry_id)
            return {"job_id": job_id, "status": (finished or {}).get("status", "cancelled")}

        finished = repo.complete_job(
            job_id, owner=owner, result=result if isinstance(result, dict) else {"result": result},
            token=ctx._lease_token or None,
            version=ctx._lease_version or None,
        )
        rc.xack(stream_name, DEFAULT_GROUP, entry_id)
        return {"job_id": job_id, "status": finished["status"], "result": finished.get("result_reference")}

    except WorkflowCancelled:
        finished = repo.finalize_cancel_if_requested(
            job_id, owner=owner,
            token=ctx._lease_token or None,
            version=ctx._lease_version or None,
        ) or repo.fail_job(
            job_id, owner=owner, error_code="cancelled", error_redacted="cancelled", retry=False,
            token=ctx._lease_token or None,
            version=ctx._lease_version or None,
        )
        rc.xack(stream_name, DEFAULT_GROUP, entry_id)
        return {"job_id": job_id, "status": finished.get("status", "cancelled")}
    except WorkflowRetryable as exc:
        finished = repo.fail_job(
            job_id, owner=owner, error_code=exc.code, error_redacted=redact_error(exc), retry=True,
            token=ctx._lease_token or None,
            version=ctx._lease_version or None,
        )
        rc.xack(stream_name, DEFAULT_GROUP, entry_id)
        return {"job_id": job_id, "status": finished["status"], "error_code": exc.code}
    except LeaseLost:
        # Don't ACK - let another worker pick it up
        return {"job_id": job_id, "status": "lease_lost"}
    except Exception as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        log.warning("job %s handler error: %s", job_id, code)
        finished = repo.fail_job(
            job_id, owner=owner, error_code=str(code)[:80],
            error_redacted=str(exc)[:500], retry=True,
            token=ctx._lease_token or None,
            version=ctx._lease_version or None,
        )
        rc.xack(stream_name, DEFAULT_GROUP, entry_id)
        return {"job_id": job_id, "status": finished["status"], "error_code": str(code)[:80]}
    finally:
        _stop_hb()


def run_worker_once(
    *,
    queues: list[str] | None = None,
    reclaim: bool = True,
    block_ms: int = 200,
    pending: bool = True,
    pending_min_idle_ms: int = 30000,
) -> dict[str, Any] | None:
    _require_enabled()
    if reclaim:
        reclaim_expired_leases(limit=20)
    if pending:
        recover_pending_messages(queues=queues, min_idle_ms=pending_min_idle_ms, limit=20)
    return process_one(queues=queues, block_ms=block_ms)


# ── Persistent Worker ───────────────────────────────────────────────────────

def run_worker_loop(
    *,
    queues: list[str] | None = None,
    reclaim_interval: float = 5.0,
    dispatch_interval: float = 2.0,
    recovery_interval: float = 60.0,
    pending_interval: float = 5.0,
    idle_sleep: float = 0.5,
    shutdown_event: asyncio.Event | None = None,
) -> None:
    """Run a persistent worker loop. Blocks until shutdown_event is set."""
    _require_enabled()
    owner = repo.new_worker_owner()
    queues = queues or ["default"]
    log.info("workflow worker starting: owner=%s queues=%s", owner, queues)

    _shutdown = shutdown_event or asyncio.Event()
    _last_reclaim = 0.0
    _last_dispatch = 0.0
    _last_recovery = 0.0
    _last_pending = 0.0
    _last_delivery = 0.0

    # Signal handling
    _exit = [False]

    def _signal_handler(sig, frame):
        log.info("workflow worker received signal %s, shutting down...", sig)
        _exit[0] = True
        _shutdown.set()

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    while not _exit[0] and not _shutdown.is_set():
        try:
            now = time.time()

            # Periodic reclaim + delivery promote
            if now - _last_reclaim >= reclaim_interval:
                reclaim_expired_leases(limit=50)
                repo.promote_delivery_retry(limit=50)
                _last_reclaim = now

            # Periodic outbox dispatch
            if now - _last_dispatch >= dispatch_interval:
                dispatch_outbox(limit=20)
                _last_dispatch = now

            # Periodic Redis recovery
            if now - _last_recovery >= recovery_interval:
                recover_from_redis_loss(limit=200)
                _last_recovery = now

            # Periodic pending message recovery
            if now - _last_pending >= pending_interval:
                recover_pending_messages(queues=queues, owner=owner, limit=20)
                _last_pending = now

            # Periodic delivery processing
            if now - _last_delivery >= pending_interval:
                from grok2api.workflow.delivery import process_delivery_once
                try:
                    process_delivery_once(limit=5)
                except Exception as exc:
                    log.warning("delivery cycle error: %s", exc)
                _last_delivery = now

            # Process one job
            result = process_one(queues=queues, owner=owner, block_ms=1000)
            if result is None:
                time.sleep(idle_sleep)
        except KeyboardInterrupt:
            _exit[0] = True
            break
        except WorkflowDisabled:
            log.warning("workflow disabled, worker exiting")
            break
        except Exception as exc:
            log.error("workflow worker error: %s", exc, exc_info=True)
            time.sleep(2.0)

    log.info("workflow worker stopped: owner=%s", owner)


# ── built-in smoke handlers are registered in grok2api.workflow.registry ──
# The registry module is imported here to ensure handlers are registered.
# There is no circular import because registry.py no longer imports from engine._HANDLERS;
# it only uses the local _registry dict and engine.py looks up handlers via get_spec().
from grok2api.workflow import registry as _registry  # noqa: F401