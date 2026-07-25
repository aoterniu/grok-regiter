"""Handler Schema Registry — Pydantic payload/result models per job_type.

Each registered job type declares:
  - handler callable
  - payload Pydantic model (validate on enqueue, reject plaintext secrets)
  - result schema (optional, for reference)
  - allowed_queue(s)
  - timeout / retry policy
  - secret_field_paths: dot-separated paths that must be vault://<uuid>
  - non_secret allowlist / length limits

Secret contract:
  - Fields declared as secret_field_paths: only vault://<uuid> accepted, plaintext rejected
  - Non-secret fields: secret-like shapes (sk-*, JWT, etc.) also rejected
  - Vault refs preserved intact through persistence
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel, Field
from pydantic import field_validator

from grok2api.workflow.redaction import (
    _SECRET_SHAPE_RE,
    _VAULT_REF_RE,
    _SENSITIVE_KEYS,
    is_vault_ref,
)

# --------------------------------------------------------------------------- #
#  Built-in payload models
# --------------------------------------------------------------------------- #

class EchoPayload(BaseModel):
    """Payload for workflow.echo — trivial smoke test."""
    message: str = Field(default="ok", max_length=2000)

    @field_validator("message")
    @classmethod
    def _validate_message(cls, v: str) -> str:
        return _reject_secret_shape(v)


class FailPayload(BaseModel):
    """Payload for workflow.fail — injected failure mode."""
    mode: str = Field(default="retryable", max_length=100, pattern=r"^(retryable|permanent)$")

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, v: str) -> str:
        if v not in ("retryable", "permanent"):
            raise ValueError("mode must be 'retryable' or 'permanent'")
        return v


# --------------------------------------------------------------------------- #
#  Delivery probe payload (for delivery integration tests)
# --------------------------------------------------------------------------- #

class DeliveryProbePayload(BaseModel):
    """Payload for workflow.delivery_probe — triggers a delivery job."""
    destination_type: str = Field(default="sub2api", max_length=100)
    fail_n_times: int = Field(default=0, ge=0, le=100)
    always_fail: bool = Field(default=False)
    @field_validator("destination_type")
    @classmethod
    def _validate_destination_type(cls, v: str) -> str:
        return _reject_secret_shape(v)


# --------------------------------------------------------------------------- #
#  Registry core
# --------------------------------------------------------------------------- #

Handler = Callable[[dict[str, Any], Any], dict[str, Any] | None]


@dataclass
class JobTypeSpec:
    """Specification for a registered job type."""
    job_type: str
    handler: Handler
    payload_model: type[BaseModel]
    result_model: type[BaseModel] | None = None
    allowed_queues: frozenset[str] = field(default_factory=lambda: frozenset({"default"}))
    timeout_sec: int = 300
    max_attempts: int = 5
    retry_delay_sec: int = 5
    # Dot-separated paths to fields that MUST be vault://<uuid>
    secret_field_paths: frozenset[str] = field(default_factory=frozenset)
    # Max length for string fields (applied during validation)
    max_string_length: int = 2000


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #

def _reject_secret_shape(v: str) -> str:
    """Reject a string value if it looks like a secret even in a non-secret field."""
    if not isinstance(v, str):
        return v
    from grok2api.workflow.errors import WorkflowValidationError
    if _SECRET_SHAPE_RE.search(v):
        raise WorkflowValidationError("secret_shape_detected",
            "value contains a secret-like pattern (sk-*, JWT, etc.)")
    # Reject if it looks like a sensitive key name being smuggled in value
    lv = v.lower()
    for s in _SENSITIVE_KEYS:
        if s in lv and len(v) > 20:
            raise WorkflowValidationError("secret_keyword_detected",
                f"value resembles a secret (key pattern: {s})")
    return v.strip()[:2000]


def _validate_payload_with_spec(
    payload: dict[str, Any] | None,
    spec: JobTypeSpec,
) -> dict[str, Any]:
    """Validate raw payload dict against spec.

    Returns the validated (and possibly cleaned) payload dict.
    Raises ValidationError on failure.
    Pydantic model fields are validated strictly; extra fields beyond the
    model are kept but checked for secret shapes via reject_plaintext_secret.
    """
    raw = dict(payload or {})
    # 1. Validate secret_field_paths: only vault://<uuid> allowed
    for path in spec.secret_field_paths:
        parts = path.split(".")
        val = raw
        for p in parts:
            if isinstance(val, dict):
                val = val.get(p, _MISSING)
            else:
                val = _MISSING
                break
        if val is not _MISSING and val is not None:
            if not isinstance(val, str) or not is_vault_ref(val):
                from grok2api.workflow.errors import WorkflowValidationError
                raise WorkflowValidationError("invalid_secret_ref",
                    f"secret field '{path}' must be a vault://<uuid> reference, "
                    f"got: {type(val).__name__}"
                )

    # 2. Run Pydantic model validation for known fields
    model = spec.payload_model(**raw)
    validated = model.model_dump(exclude_unset=False)

    # 3. Preserve extra fields (not in model) but validate secret shapes
    known_fields = set(model.__class__.model_fields.keys())
    for k, v in raw.items():
        if k not in known_fields:
            # Extra field: reject secret shapes, keep otherwise
            if isinstance(v, str):
                _reject_secret_shape(v)
            validated[k] = v

    # 4. Apply secret_field_paths: if a field is declared secret, ensure vault ref
    secret_field_paths = spec.secret_field_paths
    if secret_field_paths:
        for path in secret_field_paths:
            parts = path.split(".")
            val = validated
            for p in parts:
                if isinstance(val, dict):
                    val = val.get(p, _MISSING)
                else:
                    val = _MISSING
                    break
            if val is not _MISSING and val is not None:
                if not isinstance(val, str) or not is_vault_ref(val):
                    from grok2api.workflow.errors import WorkflowValidationError
                    raise WorkflowValidationError("invalid_secret_ref",
                        f"secret field '{path}' must be a vault://<uuid> reference, "
                        f"got: {type(val).__name__}"
                    )

    return validated


_MISSING = object()


# --------------------------------------------------------------------------- #
#  Registry
# --------------------------------------------------------------------------- #

_registry: dict[str, JobTypeSpec] = {}

def register_job_type(spec: JobTypeSpec) -> None:
    """Register a job type with full spec.

    Engine._execute_leased looks up handlers via get_spec(), so there is no
    circular import or shared mutable dict dependency between engine and registry.
    """
    jt = spec.job_type
    _registry[jt] = spec


def get_spec(job_type: str) -> JobTypeSpec | None:
    """Look up a registered spec."""
    return _registry.get(job_type)


def validate_payload(job_type: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    """Validate payload for a registered job type.

    Raises WorkflowValidationError if job_type unknown or payload invalid.
    Returns validated (cleaned) payload dict.
    """
    from grok2api.workflow.errors import WorkflowValidationError
    spec = _registry.get(job_type)
    if spec is None:
        raise WorkflowValidationError(f"unknown_job_type", f"unknown job_type: {job_type}")
    try:
        return _validate_payload_with_spec(payload, spec)
    except WorkflowValidationError:
        raise
    except Exception as exc:
        msg = str(exc).split("\n")[0] if str(exc) else "invalid payload"
        raise WorkflowValidationError("invalid_payload", msg) from exc


def registered_types() -> frozenset[str]:
    return frozenset(_registry.keys())


# --------------------------------------------------------------------------- #
#  Register built-in types
# --------------------------------------------------------------------------- #

def _echo_handler(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
    from grok2api.workflow.engine import JobContext
    payload = job.get("payload_redacted") or {}

    def step_echo() -> dict[str, Any]:
        ctx.heartbeat()
        return {"echo": payload.get("message", "ok"), "job_id": job["id"]}

    out = ctx.step("echo", step_echo)
    return out or {}


def _fail_handler(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
    from grok2api.workflow.engine import JobContext
    from grok2api.workflow.errors import WorkflowRetryable, WorkflowError
    payload = job.get("payload_redacted") or {}
    mode = str(payload.get("mode") or "retryable")

    def step_fail() -> dict[str, Any]:
        if mode == "retryable":
            raise WorkflowRetryable("injected_retry", "injected retryable failure")
        raise WorkflowError("injected_fail", "injected permanent failure")

    ctx.step("fail", step_fail)
    return {}


def _delivery_probe_handler(job: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Trigger a delivery job from the probe handler.

    The probe handler creates a delivery_job row and returns the delivery_id.
    Actual delivery is done by the delivery worker loop, not inline.
    """
    from grok2api.workflow import repository as repo
    payload = job.get("payload_redacted") or {}
    dest = str(payload.get("destination_type", "sub2api"))
    fail_n = int(payload.get("fail_n_times", 0))
    always_fail = bool(payload.get("always_fail", False))

    def step_create_delivery() -> dict[str, Any]:
        ctx.heartbeat()
        delivery = repo.create_delivery_job(
            source_type="workflow",
            source_id=job["id"],
            destination_type=dest,
            idempotency_key=f"probe-{job['id']}",
            payload={
                "destination_type": dest,
                "fail_n_times": fail_n,
                "always_fail": always_fail,
                "original_message": payload.get("message", ""),
            },
        )
        if delivery:
            return {"delivery_id": delivery["id"], "destination_type": dest}
        return {"error": "delivery creation failed"}

    out = ctx.step("create_delivery", step_create_delivery)
    return out or {}


# Register built-in types
register_job_type(JobTypeSpec(
    job_type="workflow.echo",
    handler=_echo_handler,
    payload_model=EchoPayload,
    secret_field_paths=frozenset(),
))

register_job_type(JobTypeSpec(
    job_type="workflow.fail",
    handler=_fail_handler,
    payload_model=FailPayload,
    secret_field_paths=frozenset(),
))

register_job_type(JobTypeSpec(
    job_type="workflow.secret_test",
    handler=_echo_handler,
    payload_model=EchoPayload,
    secret_field_paths=frozenset({"api_token"}),
    allowed_queues=frozenset({"default"}),
))

register_job_type(JobTypeSpec(
    job_type="workflow.delivery_probe",
    handler=_delivery_probe_handler,
    payload_model=DeliveryProbePayload,
    secret_field_paths=frozenset(),
    allowed_queues=frozenset({"default", "delivery"}),
))