"""PostgreSQL repository for workflow jobs (authority)."""
from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from grok2api.store.pg import connection, json_dump, pg_enabled
from grok2api.workflow.errors import WorkflowConflict, WorkflowNotFound
from grok2api.workflow.redaction import redact_payload

TERMINAL = frozenset({"completed", "failed", "cancelled", "dead_letter"})
ACTIVE_LEASE = frozenset({"leased", "running", "waiting_external"})

_JOB_COLS = (
    "id", "job_type", "queue", "status", "priority", "idempotency_key",
    "idempotency_scope_type", "idempotency_scope_id",
    "owner_user_id", "project_id", "payload_redacted", "payload_hash", "result_reference",
    "current_step", "progress_current", "progress_total", "attempt", "max_attempts",
    "next_run_at", "lease_owner", "lease_token", "lease_version",
    "lease_expires_at", "dispatch_version", "cancel_requested",
    "last_error_code", "last_error_redacted", "created_at", "updated_at", "finished_at",
)
_JOB_SELECT = ", ".join(_JOB_COLS)
_JOB_RETURNING = f"RETURNING {_JOB_SELECT}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _require_pg() -> None:
    if not pg_enabled():
        raise RuntimeError("PostgreSQL is required for workflow")


def _row_to_job(row: tuple[Any, ...]) -> dict[str, Any]:
    out = dict(zip(_JOB_COLS, row))
    for k in ("payload_redacted", "result_reference"):
        v = out.get(k)
        if isinstance(v, str):
            try:
                out[k] = json.loads(v)
            except Exception:
                out[k] = {}
    return out


def _make_scope(
    owner_user_id: str | None = None,
    project_id: str | None = None,
) -> tuple[str, str]:
    """Determine idempotency scope from project/user."""
    if project_id:
        return ("project", str(project_id))
    if owner_user_id:
        return ("user", str(owner_user_id))
    return ("system", "system")


def create_job(
    *,
    job_type: str,
    queue: str = "default",
    payload: dict[str, Any] | None = None,
    priority: int = 100,
    idempotency_key: str | None = None,
    owner_user_id: str | None = None,
    project_id: str | None = None,
    max_attempts: int = 5,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Create a workflow job with scoped idempotency and payload conflict detection.

    Raises WorkflowConflict (409) if same scope+key exists with different payload.
    """
    _require_pg()
    jid = job_id or uuid.uuid4().hex
    redacted = redact_payload(payload or {})
    # Compute canonical JSON hash for payload comparison
    canonical = json.dumps(redacted, sort_keys=True, ensure_ascii=False, default=str)
    payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    scope_type, scope_id = _make_scope(owner_user_id, project_id)
    with connection() as conn:
        with conn.cursor() as cur:
            if idempotency_key:
                # Scoped idempotency lookup with payload comparison
                cur.execute(
                    f"""SELECT {_JOB_SELECT} FROM workflow_jobs
                        WHERE idempotency_scope_type=%s
                          AND idempotency_scope_id=%s
                          AND job_type=%s
                          AND idempotency_key=%s""",
                    (scope_type, scope_id, job_type, idempotency_key),
                )
                existing = cur.fetchone()
                if existing:
                    existing_job = _row_to_job(existing)
                    existing_hash = existing_job.get("payload_hash") or _compute_payload_hash(
                        existing_job.get("payload_redacted", {})
                    )
                    if existing_hash == payload_hash:
                        conn.commit()
                        return existing_job
                    else:
                        conn.rollback()
                        raise WorkflowConflict(
                            "idempotency_conflict",
                            "Idempotency key exists with different payload",
                        )
            # Concurrent-safe insert with SAVEPOINT for unique violation recovery
            cur.execute("SAVEPOINT workflow_create_job")
            try:
                cur.execute(
                    f"""INSERT INTO workflow_jobs(
                         id, job_type, queue, status, priority, idempotency_key,
                         idempotency_scope_type, idempotency_scope_id,
                         owner_user_id, project_id, payload_redacted, payload_hash,
                         max_attempts, next_run_at
                       ) VALUES (%s,%s,%s,'queued',%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,now())
                       {_JOB_RETURNING}""",
                    (
                        jid, job_type, queue, int(priority), idempotency_key,
                        scope_type, scope_id,
                        owner_user_id, project_id, json_dump(redacted), payload_hash,
                        max(1, int(max_attempts)),
                    ),
                )
                row = cur.fetchone()
                cur.execute("RELEASE SAVEPOINT workflow_create_job")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT workflow_create_job")
                # Unique violation: fetch existing job
                if idempotency_key:
                    cur.execute(
                        f"""SELECT {_JOB_SELECT} FROM workflow_jobs
                            WHERE idempotency_scope_type=%s
                              AND idempotency_scope_id=%s
                              AND job_type=%s
                              AND idempotency_key=%s""",
                        (scope_type, scope_id, job_type, idempotency_key),
                    )
                    existing = cur.fetchone()
                    if existing:
                        existing_job = _row_to_job(existing)
                        existing_hash = existing_job.get("payload_hash") or _compute_payload_hash(
                            existing_job.get("payload_redacted", {})
                        )
                        if existing_hash == payload_hash:
                            conn.commit()
                            return existing_job
                        else:
                            conn.rollback()
                            raise WorkflowConflict(
                                "idempotency_conflict",
                                "Idempotency key exists with different payload",
                            )
                raise
            _append_event(cur, jid, "job.created", detail={"queue": queue, "job_type": job_type})
        conn.commit()
    return _row_to_job(row)


def _compute_payload_hash(payload: dict[str, Any]) -> str:
    """Compute canonical JSON hash of a payload dict."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_job(job_id: str) -> dict[str, Any] | None:
    _require_pg()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_JOB_SELECT} FROM workflow_jobs WHERE id=%s",
                (job_id,),
            )
            row = cur.fetchone()
    return _row_to_job(row) if row else None


def request_cancel(job_id: str) -> dict[str, Any]:
    _require_pg()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET cancel_requested=true,
                          status=CASE
                            WHEN status IN ('queued','retry_wait') THEN 'cancelled'
                            WHEN status IN ('leased','running','waiting_external') THEN 'cancel_requested'
                            ELSE status
                          END,
                          finished_at=CASE
                            WHEN status IN ('queued','retry_wait') THEN now()
                            ELSE finished_at
                          END,
                          updated_at=now()
                    WHERE id=%s
                {_JOB_RETURNING}""",
                (job_id,),
            )
            row = cur.fetchone()
            if not row:
                raise WorkflowNotFound()
            _append_event(cur, job_id, "job.cancel_requested")
        conn.commit()
    return _row_to_job(row)


def lease_job(
    job_id: str,
    *,
    owner: str,
    lease_ttl_sec: int = 30,
    stream_id: str | None = None,
) -> dict[str, Any] | None:
    """CAS queued (or expired lease) -> leased with fencing token/version."""
    _require_pg()
    expires = _now() + timedelta(seconds=max(5, int(lease_ttl_sec)))
    lease_token = secrets.token_hex(16)
    with connection() as conn:
        with conn.cursor() as cur:
            # Get current lease_version for fencing
            cur.execute(
                "SELECT lease_version, status FROM workflow_jobs WHERE id=%s FOR UPDATE",
                (job_id,),
            )
            meta = cur.fetchone()
            if not meta:
                conn.rollback()
                return None
            current_version, status = meta
            if status in TERMINAL:
                conn.rollback()
                return None
            if status in ACTIVE_LEASE:
                # Check if lease is expired
                cur.execute(
                    "SELECT lease_expires_at FROM workflow_jobs WHERE id=%s",
                    (job_id,),
                )
                exp = cur.fetchone()
                if exp and exp[0] and exp[0] > _now():
                    conn.rollback()
                    return None  # Lease still active
            # CAS update with fencing
            new_version = int(current_version) + 1
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET status='leased',
                          lease_owner=%s,
                          lease_token=%s,
                          lease_version=%s,
                          lease_expires_at=%s,
                          attempt=attempt+1,
                          updated_at=now()
                    WHERE id=%s
                      AND cancel_requested=false
                      AND (
                        status='queued'
                        OR (
                          status IN ('leased','running','waiting_external')
                          AND lease_expires_at IS NOT NULL
                          AND lease_expires_at < now()
                        )
                      )
                      AND (next_run_at IS NULL OR next_run_at <= now())
                {_JOB_RETURNING}""",
                (owner, lease_token, new_version, expires, job_id),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            # Record attempt
            job = _row_to_job(row)
            _record_attempt(cur, job_id, attempt_no=int(job["attempt"]),
                            lease_owner=owner, lease_token=lease_token,
                            lease_version=new_version, lease_expires_at=expires)
            detail = {"owner": owner, "lease_token": lease_token[:8] + "...", "version": new_version}
            if stream_id:
                detail["stream_id"] = stream_id
            _append_event(cur, job_id, "job.leased", detail=detail)
        conn.commit()
    return _row_to_job(row)


def _record_attempt(cur: Any, job_id: str, *, attempt_no: int,
                    lease_owner: str, lease_token: str, lease_version: int,
                    lease_expires_at: datetime | None = None) -> str:
    """Insert a workflow_attempts row."""
    aid = uuid.uuid4().hex
    cur.execute(
        """INSERT INTO workflow_attempts(
             id, job_id, attempt_no, lease_owner, lease_token, lease_version,
             status, started_at, lease_expires_at
           ) VALUES (%s,%s,%s,%s,%s,%s,'running',now(),%s)
           ON CONFLICT (job_id, attempt_no) DO UPDATE SET
             lease_owner=EXCLUDED.lease_owner,
             lease_token=EXCLUDED.lease_token,
             lease_version=EXCLUDED.lease_version,
             lease_expires_at=EXCLUDED.lease_expires_at,
             status='running',
             last_heartbeat_at=now()
           RETURNING id""",
        (aid, job_id, int(attempt_no), lease_owner, lease_token, int(lease_version),
         lease_expires_at),
    )
    return str(cur.fetchone()[0])


def _check_lease(cur: Any, job_id: str, *, owner: str, token: str | None = None,
                 version: int | None = None) -> bool:
    """Verify lease ownership with fencing. Returns True if valid."""
    if token is not None:
        cur.execute(
            "SELECT 1 FROM workflow_jobs WHERE id=%s AND lease_owner=%s AND lease_token=%s"
            " AND lease_expires_at > now() AND status IN ('leased','running','waiting_external','cancel_requested')",
            (job_id, owner, token),
        )
    elif version is not None:
        cur.execute(
            "SELECT 1 FROM workflow_jobs WHERE id=%s AND lease_owner=%s AND lease_version=%s"
            " AND lease_expires_at > now() AND status IN ('leased','running','waiting_external','cancel_requested')",
            (job_id, owner, int(version)),
        )
    else:
        cur.execute(
            "SELECT 1 FROM workflow_jobs WHERE id=%s AND lease_owner=%s"
            " AND lease_expires_at > now() AND status IN ('leased','running','waiting_external','cancel_requested')",
            (job_id, owner),
        )
    return cur.fetchone() is not None


def mark_running(job_id: str, *, owner: str, step: str | None = None,
                 token: str | None = None, version: int | None = None) -> bool:
    with connection() as conn:
        with conn.cursor() as cur:
            if not _check_lease(cur, job_id, owner=owner, token=token, version=version):
                conn.rollback()
                return False
            tag = ""
            if token:
                tag = " AND lease_token=%s"
            elif version is not None:
                tag = " AND lease_version=%s"
            params = [step, job_id, owner]
            if token:
                params.append(token)
            elif version is not None:
                params.append(int(version))
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET status='running', current_step=COALESCE(%s, current_step), updated_at=now()
                    WHERE id=%s AND lease_owner=%s{tag}
                      AND status IN ('leased','running','waiting_external')
                      AND cancel_requested=false""",
                params,
            )
            ok = cur.rowcount == 1
            if ok and step:
                _append_event(cur, job_id, "job.running", step_name=step)
        conn.commit()
    return ok


def heartbeat(job_id: str, *, owner: str, lease_ttl_sec: int = 30,
              token: str | None = None, version: int | None = None) -> bool:
    expires = _now() + timedelta(seconds=max(5, int(lease_ttl_sec)))
    with connection() as conn:
        with conn.cursor() as cur:
            tag = ""
            params = [expires, job_id, owner]
            if token:
                tag = " AND lease_token=%s"
                params.append(token)
            elif version is not None:
                tag = " AND lease_version=%s"
                params.append(int(version))
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET lease_expires_at=%s, updated_at=now()
                    WHERE id=%s AND lease_owner=%s{tag}
                      AND status IN ('leased','running','waiting_external','cancel_requested')
                      AND lease_expires_at > now()""",
                params,
            )
            ok = cur.rowcount == 1
            if ok:
                # Also update the attempt heartbeat
                try:
                    cur.execute(
                        """UPDATE workflow_attempts SET last_heartbeat_at=now(), lease_expires_at=%s
                           WHERE id = (
                             SELECT id FROM workflow_attempts
                              WHERE job_id=%s AND lease_owner=%s AND status='running'
                              ORDER BY attempt_no DESC LIMIT 1
                           )""",
                        (expires, job_id, owner),
                    )
                except Exception:
                    pass
        conn.commit()
    return ok


def complete_job(
    job_id: str,
    *,
    owner: str,
    token: str | None = None,
    version: int | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with connection() as conn:
        with conn.cursor() as cur:
            tag = ""
            params = [json_dump(redact_payload(result or {})), job_id, owner]
            if token:
                tag = " AND lease_token=%s"
                params.append(token)
            elif version is not None:
                tag = " AND lease_version=%s"
                params.append(int(version))
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET status='completed',
                          result_reference=%s::jsonb,
                          lease_owner=NULL,
                          lease_token=NULL,
                          lease_expires_at=NULL,
                          finished_at=now(),
                          updated_at=now(),
                          last_error_code=NULL,
                          last_error_redacted=NULL
                    WHERE id=%s AND lease_owner=%s{tag}
                      AND status IN ('leased','running','waiting_external')
                      AND lease_expires_at > now()
                {_JOB_RETURNING}""",
                params,
            )
            row = cur.fetchone()
            if not row:
                raise WorkflowConflict("lease_lost", "complete lost lease")
            # Finalize attempt
            _finalize_attempt(cur, job_id, owner, status="completed")
            _append_event(cur, job_id, "job.completed")
        conn.commit()
    return _row_to_job(row)


def _map_attempt_status(job_status: str) -> str:
    """Map job-level status to attempt-level status."""
    if job_status in {"completed", "cancelled"}:
        return job_status
    if job_status in {"retry_wait", "failed", "dead_letter"}:
        return "failed"
    return "failed"  # Default


def _finalize_attempt(cur: Any, job_id: str, owner: str, status: str,
                      error_code: str | None = None, error_redacted: str | None = None) -> None:
    attempt_status = _map_attempt_status(status)
    cur.execute(
        """UPDATE workflow_attempts
              SET status=%s, finished_at=now(), error_code=%s, error_redacted=%s
           WHERE id = (
             SELECT id FROM workflow_attempts
              WHERE job_id=%s AND lease_owner=%s AND status='running'
              ORDER BY attempt_no DESC LIMIT 1
           )""",
        (attempt_status, error_code, error_redacted, job_id, owner),
    )


def fail_job(
    job_id: str,
    *,
    owner: str,
    token: str | None = None,
    version: int | None = None,
    error_code: str,
    error_redacted: str,
    retry: bool,
    retry_delay_sec: int = 5,
) -> dict[str, Any]:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT attempt, max_attempts, cancel_requested, status FROM workflow_jobs WHERE id=%s FOR UPDATE",
                (job_id,),
            )
            meta = cur.fetchone()
            if not meta:
                raise WorkflowNotFound()
            attempt, max_attempts, cancel_requested, status = meta
            if status in TERMINAL:
                return get_job(job_id)
            if not _check_lease(cur, job_id, owner=owner, token=token, version=version):
                raise WorkflowConflict("lease_lost", "fail lost lease")
            if cancel_requested:
                new_status = "cancelled"
                next_run = None
                finished = _now()
            elif retry and int(attempt) < int(max_attempts):
                new_status = "retry_wait"
                next_run = _now() + timedelta(seconds=max(1, int(retry_delay_sec)))
                finished = None
            elif retry and int(attempt) >= int(max_attempts):
                new_status = "dead_letter"
                next_run = None
                finished = _now()
            else:
                new_status = "failed"
                next_run = None
                finished = _now()
            tag = ""
            params = [new_status, str(error_code)[:80], str(error_redacted)[:500],
                      next_run, finished, job_id, owner]
            if token:
                tag = " AND lease_token=%s"
                params.append(token)
            elif version is not None:
                tag = " AND lease_version=%s"
                params.append(int(version))
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET status=%s,
                          last_error_code=%s,
                          last_error_redacted=%s,
                          next_run_at=%s,
                          lease_owner=NULL,
                          lease_token=NULL,
                          lease_expires_at=NULL,
                          finished_at=COALESCE(%s, finished_at),
                          updated_at=now()
                    WHERE id=%s AND lease_owner=%s{tag}
                {_JOB_RETURNING}""",
                params,
            )
            row = cur.fetchone()
            if not row:
                raise WorkflowConflict("lease_lost", "fail lost lease")
            job = _row_to_job(row)
            # Finalize attempt
            _finalize_attempt(cur, job_id, owner, status=new_status,
                              error_code=error_code, error_redacted=error_redacted)
            _append_event(
                cur, job_id, f"job.{new_status}",
                detail={"error_code": error_code},
            )
            if new_status == "dead_letter":
                cur.execute(
                    """INSERT INTO workflow_dead_letters(
                         id, job_id, job_type, queue, last_error_code, last_error_redacted,
                         payload_redacted, attempts
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                       ON CONFLICT (job_id) DO UPDATE SET
                         last_error_code=EXCLUDED.last_error_code,
                         last_error_redacted=EXCLUDED.last_error_redacted,
                         attempts=EXCLUDED.attempts""",
                    (
                        uuid.uuid4().hex, job_id, job["job_type"], job["queue"],
                        error_code, str(error_redacted)[:500],
                        json_dump(job.get("payload_redacted") or {}),
                        int(job["attempt"]),
                    ),
                )
        conn.commit()
    return job


def promote_retry_ready(limit: int = 50) -> list[str]:
    """retry_wait with next_run_at <= now -> queued."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE workflow_jobs
                      SET status='queued', updated_at=now()
                    WHERE id IN (
                      SELECT id FROM workflow_jobs
                       WHERE status='retry_wait'
                         AND (next_run_at IS NULL OR next_run_at <= now())
                         AND cancel_requested=false
                       ORDER BY next_run_at NULLS FIRST
                       FOR UPDATE SKIP LOCKED
                       LIMIT %s
                    )
                RETURNING id""",
                (max(1, int(limit)),),
            )
            ids = [str(r[0]) for r in cur.fetchall()]
            for jid in ids:
                _append_event(cur, jid, "job.requeued")
        conn.commit()
    return ids


def reclaim_expired(limit: int = 50) -> list[str]:
    """Expired leases -> queued for redelivery. Clears fencing tokens."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE workflow_jobs
                      SET status=CASE WHEN cancel_requested THEN 'cancelled' ELSE 'queued' END,
                          lease_owner=NULL,
                          lease_token=NULL,
                          lease_expires_at=NULL,
                          finished_at=CASE WHEN cancel_requested THEN now() ELSE finished_at END,
                          updated_at=now()
                    WHERE id IN (
                      SELECT id FROM workflow_jobs
                       WHERE status IN ('leased','running','waiting_external','cancel_requested')
                         AND lease_expires_at IS NOT NULL
                         AND lease_expires_at < now()
                       ORDER BY lease_expires_at
                       FOR UPDATE SKIP LOCKED
                       LIMIT %s
                    )
                RETURNING id, status""",
                (max(1, int(limit)),),
            )
            rows = cur.fetchall()
            ids = []
            for jid, status in rows:
                ids.append(str(jid))
                # Finalize any running attempts
                try:
                    cur.execute(
                        """UPDATE workflow_attempts SET status='cancelled', finished_at=now()
                           WHERE job_id=%s AND status='running'""",
                        (str(jid),),
                    )
                except Exception:
                    pass
                _append_event(cur, str(jid), "job.reclaimed", detail={"status": status})
        conn.commit()
    return ids


def finalize_cancel_if_requested(job_id: str, *, owner: str,
                                  token: str | None = None,
                                  version: int | None = None) -> dict[str, Any] | None:
    with connection() as conn:
        with conn.cursor() as cur:
            tag = ""
            params = [job_id, owner]
            if token:
                tag = " AND lease_token=%s"
                params.append(token)
            elif version is not None:
                tag = " AND lease_version=%s"
                params.append(int(version))
            cur.execute(
                f"""UPDATE workflow_jobs
                      SET status='cancelled',
                          lease_owner=NULL,
                          lease_token=NULL,
                          lease_expires_at=NULL,
                          finished_at=now(),
                          updated_at=now()
                    WHERE id=%s AND lease_owner=%s{tag} AND cancel_requested=true
                      AND status IN ('leased','running','waiting_external','cancel_requested')
                {_JOB_RETURNING}""",
                params,
            )
            row = cur.fetchone()
            if row:
                _finalize_attempt(cur, job_id, owner, status="cancelled")
                _append_event(cur, job_id, "job.cancelled")
        conn.commit()
    return _row_to_job(row) if row else None


def record_step(
    job_id: str,
    *,
    step_name: str,
    attempt: int,
    status: str,
    input_data: dict[str, Any] | None = None,
    output_data: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_redacted: str | None = None,
    stable_key: str | None = None,
) -> str:
    """Record a step with a stable effect key (NOT including attempt)."""
    step_id = uuid.uuid4().hex
    # Use stable_key when provided (no attempt number), fall back to old format
    effect_key = stable_key or f"{job_id}:{step_name}"
    idem_key = f"{effect_key}:{int(attempt)}"
    with connection() as conn:
        with conn.cursor() as cur:
            # Check if stable step already completed — return existing id (effect idempotency).
            # Output reuse is done by find_completed_step / ctx.step; do not create a new row.
            if stable_key:
                cur.execute(
                    """SELECT id FROM workflow_steps
                        WHERE job_id=%s AND idempotency_key LIKE %s AND status='completed'
                        ORDER BY attempt DESC LIMIT 1""",
                    (job_id, f"{effect_key}:%"),
                )
                existing = cur.fetchone()
                if existing:
                    return str(existing[0])
            cur.execute(
                """INSERT INTO workflow_steps(
                     id, job_id, step_name, status, attempt, idempotency_key,
                     input_redacted, output_redacted, error_code, error_redacted,
                     started_at, finished_at
                   ) VALUES (
                     %s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,
                     CASE WHEN %s IN ('running','completed','failed','cancelled') THEN now() ELSE NULL END,
                     CASE WHEN %s IN ('completed','failed','skipped','cancelled') THEN now() ELSE NULL END
                   )
                   ON CONFLICT (idempotency_key) DO UPDATE SET
                     status=EXCLUDED.status,
                     output_redacted=EXCLUDED.output_redacted,
                     error_code=EXCLUDED.error_code,
                     error_redacted=EXCLUDED.error_redacted,
                     finished_at=EXCLUDED.finished_at
                   RETURNING id""",
                (
                    step_id, job_id, step_name, status, int(attempt), idem_key,
                    json_dump(redact_payload(input_data or {})),
                    json_dump(redact_payload(output_data or {})),
                    error_code, (error_redacted or None) and str(error_redacted)[:500],
                    status, status,
                ),
            )
            sid = str(cur.fetchone()[0])
            _append_event(
                cur, job_id, f"step.{status}", step_name=step_name,
                detail={"attempt": attempt, "error_code": error_code},
            )
        conn.commit()
    return sid


def find_completed_step(job_id: str, stable_key: str) -> dict[str, Any] | None:
    """Find a completed step by stable key (effect idempotency).

    Returns the output_data dict if a completed step with the given stable key
    (prefix match) exists, or None if not found.
    """
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT output_redacted FROM workflow_steps
                        WHERE idempotency_key LIKE %s
                          AND status='completed'
                          AND job_id=%s
                        ORDER BY attempt DESC LIMIT 1""",
                    (f"{stable_key}:%", job_id),
                )
                row = cur.fetchone()
                if row:
                    raw = row[0]
                    if isinstance(raw, str):
                        import json
                        return json.loads(raw)
                    return dict(raw) if raw else {}
    except Exception:
        pass
    return None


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
    """List workflow jobs with optional scope filtering.

    Supports project_ids list for "IN" filtering, plus project-less owner scope.
    """
    _require_pg()
    conditions = []
    params = []
    if status:
        conditions.append("status=%s")
        params.append(status)
    if project_id:
        conditions.append("project_id=%s")
        params.append(project_id)
    if project_ids is not None:
        # Filter by project_ids list, plus project-less jobs owned by this user
        if owner_user_id:
            conditions.append("(project_id = ANY(%s) OR (project_id IS NULL AND owner_user_id=%s))")
            params.append(project_ids)
            params.append(owner_user_id)
        else:
            conditions.append("project_id = ANY(%s)")
            params.append(project_ids)
    elif owner_user_id:
        conditions.append("owner_user_id=%s")
        params.append(owner_user_id)
    if job_type:
        conditions.append("job_type=%s")
        params.append(job_type)
    where = " AND ".join(conditions) if conditions else "true"
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_JOB_SELECT} FROM workflow_jobs
                    WHERE {where}
                    ORDER BY created_at DESC
                    LIMIT %s OFFSET %s""",
                params + [max(1, min(int(limit), 200)), max(0, int(offset))],
            )
            rows = cur.fetchall()
    return [_row_to_job(r) for r in rows]


def count_jobs(
    *,
    status: str | None = None,
    project_id: str | None = None,
    project_ids: list[str] | None = None,
    owner_user_id: str | None = None,
    job_type: str | None = None,
) -> int:
    """Count workflow jobs with the same scope filtering as list_jobs."""
    _require_pg()
    conditions = []
    params = []
    if status:
        conditions.append("status=%s")
        params.append(status)
    if project_id:
        conditions.append("project_id=%s")
        params.append(project_id)
    if project_ids is not None:
        if owner_user_id:
            conditions.append("(project_id = ANY(%s) OR (project_id IS NULL AND owner_user_id=%s))")
            params.append(project_ids)
            params.append(owner_user_id)
        else:
            conditions.append("project_id = ANY(%s)")
            params.append(project_ids)
    elif owner_user_id:
        conditions.append("owner_user_id=%s")
        params.append(owner_user_id)
    if job_type:
        conditions.append("job_type=%s")
        params.append(job_type)
    where = " AND ".join(conditions) if conditions else "true"
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT COUNT(*) FROM workflow_jobs WHERE {where}""",
                params,
            )
            row = cur.fetchone()
    return int(row[0]) if row else 0


def retry_job(job_id: str, *, owner: str | None = None) -> dict[str, Any] | None:
    """Retry a terminal/dead_letter job: reset to queued with fresh attempt."""
    _require_pg()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE workflow_jobs
                      SET status='queued',
                          attempt=0,
                          lease_owner=NULL,
                          lease_token=NULL,
                          lease_expires_at=NULL,
                          last_error_code=NULL,
                          last_error_redacted=NULL,
                          finished_at=NULL,
                          next_run_at=now(),
                          updated_at=now()
                    WHERE id=%s
                      AND status IN ('dead_letter', 'failed', 'cancelled')
                    RETURNING id""",
                (job_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            _append_event(cur, job_id, "job.retry_requested", detail={"owner": owner or "unknown"})
        conn.commit()
    return get_job(job_id)


def list_events(job_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, job_id, event_type, step_name, detail, created_at
                     FROM workflow_events WHERE job_id=%s ORDER BY id ASC LIMIT %s""",
                (job_id, max(1, min(int(limit), 1000))),
            )
            rows = cur.fetchall()
    out = []
    for r in rows:
        detail = r[4]
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except Exception:
                detail = {}
        out.append({
            "id": r[0], "job_id": r[1], "event_type": r[2],
            "step_name": r[3], "detail": detail or {}, "created_at": str(r[5]),
        })
    return out


# ── Dispatch Outbox ─────────────────────────────────────────────────────────

def create_outbox_entry(
    job_id: str,
    *,
    queue: str = "default",
    dispatch_version: int = 1,
) -> dict[str, Any]:
    """Create a dispatch outbox entry (same PG transaction as job creation)."""
    _require_pg()
    oid = uuid.uuid4().hex
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO workflow_dispatch_outbox(
                     id, job_id, queue, dispatch_version, status, next_attempt_at
                   ) VALUES (%s,%s,%s,%s,'pending',now())
                   ON CONFLICT (job_id, dispatch_version) DO NOTHING
                   RETURNING id, job_id, queue, dispatch_version, status, stream_entry_id,
                             attempts, next_attempt_at, lease_owner, lease_token,
                             lease_expires_at, last_error_code, created_at, updated_at, published_at""",
                (oid, job_id, queue, int(dispatch_version)),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        return None
    keys = ("id", "job_id", "queue", "dispatch_version", "status", "stream_entry_id",
            "attempts", "next_attempt_at", "lease_owner", "lease_token",
            "lease_expires_at", "last_error_code", "created_at", "updated_at", "published_at")
    return dict(zip(keys, row))


def claim_outbox(limit: int = 20) -> list[dict[str, Any]]:
    """Claim pending/due outbox entries for publishing."""
    _require_pg()
    owner = secrets.token_hex(8)
    expires = _now() + timedelta(seconds=30)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE workflow_dispatch_outbox
                      SET status='publishing',
                          lease_owner=%s,
                          lease_token=%s,
                          lease_expires_at=%s,
                          updated_at=now()
                    WHERE id IN (
                      SELECT id FROM workflow_dispatch_outbox
                       WHERE status='pending'
                         AND (next_attempt_at IS NULL OR next_attempt_at <= now())
                       ORDER BY created_at ASC
                       FOR UPDATE SKIP LOCKED
                       LIMIT %s
                    )
                RETURNING id, job_id, queue, dispatch_version, status, stream_entry_id,
                          attempts, next_attempt_at, lease_owner, lease_token,
                          lease_expires_at, last_error_code, created_at, updated_at, published_at""",
                (owner, secrets.token_hex(16), expires, max(1, int(limit))),
            )
            rows = cur.fetchall()
        conn.commit()
    keys = ("id", "job_id", "queue", "dispatch_version", "status", "stream_entry_id",
            "attempts", "next_attempt_at", "lease_owner", "lease_token",
            "lease_expires_at", "last_error_code", "created_at", "updated_at", "published_at")
    return [dict(zip(keys, r)) for r in rows]


def mark_outbox_published(outbox_id: str, stream_entry_id: str) -> bool:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE workflow_dispatch_outbox
                      SET status='published', stream_entry_id=%s, published_at=now(), updated_at=now()
                    WHERE id=%s AND status='publishing'""",
                (stream_entry_id, outbox_id),
            )
            ok = cur.rowcount == 1
        conn.commit()
    return ok


def mark_outbox_failed(outbox_id: str, error_code: str) -> bool:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE workflow_dispatch_outbox
                      SET status='failed', last_error_code=%s, attempts=attempts+1,
                          next_attempt_at=now() + interval '5 seconds', updated_at=now()
                    WHERE id=%s AND status='publishing'""",
                (str(error_code)[:80], outbox_id),
            )
            ok = cur.rowcount == 1
        conn.commit()
    return ok


def list_queued_jobs_for_recovery(limit: int = 200) -> list[dict[str, Any]]:
    """Scan PG for eligible queued jobs that may need Redis recovery."""
    _require_pg()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_JOB_SELECT} FROM workflow_jobs
                    WHERE status='queued'
                      AND (next_run_at IS NULL OR next_run_at <= now())
                      AND cancel_requested=false
                    ORDER BY created_at ASC
                    LIMIT %s""",
                (max(1, int(limit)),),
            )
            rows = cur.fetchall()
    return [_row_to_job(r) for r in rows]


# ── Delivery Jobs ───────────────────────────────────────────────────────────

def create_delivery_job(
    *,
    source_type: str,
    source_id: str,
    destination_type: str,
    project_id: str | None = None,
    idempotency_key: str,
    payload: dict[str, Any] | None = None,
    max_attempts: int = 5,
) -> dict[str, Any]:
    _require_pg()
    did = uuid.uuid4().hex
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO delivery_jobs(
                     id, source_type, source_id, destination_type, project_id,
                     status, idempotency_key, payload_reference, max_attempts
                   ) VALUES (%s,%s,%s,%s,%s,'pending',%s,%s::jsonb,%s)
                   ON CONFLICT (destination_type, idempotency_key) DO UPDATE SET
                     updated_at=now()
                   RETURNING id, source_type, source_id, destination_type, project_id,
                             status, idempotency_key, payload_reference,
                             attempt, max_attempts, next_run_at,
                             lease_owner, lease_token, lease_version, lease_expires_at,
                             last_error_code, last_error_redacted, created_at, updated_at, finished_at""",
                (did, source_type, source_id, destination_type, project_id,
                 idempotency_key, json_dump(redact_payload(payload or {})), max(1, int(max_attempts))),
            )
            row = cur.fetchone()
        conn.commit()
    keys = ("id", "source_type", "source_id", "destination_type", "project_id",
            "status", "idempotency_key", "payload_reference",            "attempt", "max_attempts", "next_run_at",
            "lease_owner", "lease_token", "lease_version", "lease_expires_at",
            "last_error_code", "last_error_redacted", "created_at", "updated_at", "finished_at")
    return dict(zip(keys, row)) if row else None


def claim_delivery(limit: int = 20) -> list[dict[str, Any]]:
    _require_pg()
    owner = secrets.token_hex(8)
    lease_token = secrets.token_hex(16)
    expires = _now() + timedelta(seconds=60)
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE delivery_jobs
                      SET status='leased',
                          lease_owner=%s, lease_token=%s, lease_version=lease_version+1,
                          lease_expires_at=%s, attempt=attempt+1, updated_at=now()
                    WHERE id IN (
                      SELECT id FROM delivery_jobs
                       WHERE status='pending'
                         AND (next_run_at IS NULL OR next_run_at <= now())
                       ORDER BY created_at ASC
                       FOR UPDATE SKIP LOCKED
                       LIMIT %s
                    )
                RETURNING id, source_type, source_id, destination_type, project_id,
                          status, idempotency_key, payload_reference,
                          attempt, max_attempts, next_run_at,
                          lease_owner, lease_token, lease_version, lease_expires_at,
                          last_error_code, last_error_redacted, created_at, updated_at, finished_at""",
                (owner, lease_token, expires, max(1, int(limit))),
            )
            rows = cur.fetchall()
        conn.commit()
    keys = ("id", "source_type", "source_id", "destination_type", "project_id",
            "status", "idempotency_key", "payload_reference",
            "attempt", "max_attempts", "next_run_at",
            "lease_owner", "lease_token", "lease_version", "lease_expires_at",
            "last_error_code", "last_error_redacted", "created_at", "updated_at", "finished_at")
    return [dict(zip(keys, r)) for r in rows]


def complete_delivery(delivery_id: str, *, owner: str,
                     token: str,
                     version: int | None = None) -> bool:
    """Complete delivery. Requires lease_owner + lease_token (version optional)."""
    with connection() as conn:
        with conn.cursor() as cur:
            params = [delivery_id, owner, token]
            version_clause = ""
            if version is not None:
                version_clause = " AND lease_version=%s"
                params.append(int(version))
            cur.execute(
                f"""UPDATE delivery_jobs
                      SET status='delivered', lease_owner=NULL, lease_token=NULL,
                          lease_expires_at=NULL, finished_at=now(), updated_at=now()
                    WHERE id=%s AND lease_owner=%s AND lease_token=%s AND status='leased'{version_clause}""",
                params,
            )
            ok = cur.rowcount == 1
        conn.commit()
    return ok


def fail_delivery(
    delivery_id: str,
    *,
    owner: str,
    error_code: str,
    error_redacted: str,
    retry: bool = True,
    retry_delay_sec: int = 10,
    token: str,
    version: int | None = None,
) -> bool:
    """Fail a delivery. Requires lease_owner + lease_token (version optional)."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT attempt, max_attempts FROM delivery_jobs WHERE id=%s FOR UPDATE",
                (delivery_id,),
            )
            meta = cur.fetchone()
            if not meta:
                return False
            attempt, max_attempts = meta
            new_status = "dead_letter"
            next_run = None
            if retry and int(attempt) < int(max_attempts):
                new_status = "retry_wait"
                next_run = _now() + timedelta(seconds=max(1, int(retry_delay_sec)))
            params = [new_status, next_run,
                      str(error_code)[:80], str(error_redacted)[:500],
                      delivery_id, owner, token]
            version_clause = ""
            if version is not None:
                version_clause = " AND lease_version=%s"
                params.append(int(version))
            cur.execute(
                f"""UPDATE delivery_jobs
                      SET status=%s, next_run_at=%s,
                          last_error_code=%s, last_error_redacted=%s,
                          lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL,
                          updated_at=now()
                    WHERE id=%s AND lease_owner=%s AND lease_token=%s AND status='leased'{version_clause}""",
                params,
            )
            ok = cur.rowcount == 1
        conn.commit()
    return ok


def promote_delivery_retry(limit: int = 50) -> list[str]:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE delivery_jobs
                      SET status='pending', updated_at=now()
                    WHERE id IN (
                      SELECT id FROM delivery_jobs
                       WHERE status='retry_wait'
                         AND (next_run_at IS NULL OR next_run_at <= now())
                       ORDER BY next_run_at NULLS FIRST
                       FOR UPDATE SKIP LOCKED
                       LIMIT %s
                    )
                RETURNING id""",
                (max(1, int(limit)),),
            )
            ids = [str(r[0]) for r in cur.fetchall()]
        conn.commit()
    return ids


def _append_event(
    cur: Any,
    job_id: str,
    event_type: str,
    *,
    step_name: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    cur.execute(
        """INSERT INTO workflow_events(job_id, event_type, step_name, detail)
           VALUES (%s,%s,%s,%s::jsonb)""",
        (job_id, event_type, step_name, json_dump(redact_payload(detail or {}))),
    )


def new_worker_owner() -> str:
    from grok2api.store.redis_client import worker_id
    return f"{worker_id()}:{secrets.token_hex(4)}"
