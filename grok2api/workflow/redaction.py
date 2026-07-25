"""Redact workflow payloads before persistence.

Security contract:
- Vault Refs (vault://<uuid>) are preserved intact (not redacted)
- Known secret field names are redacted to '***'
- Plaintext secrets in non-secret fields are NOT guaranteed to be caught
  (defense-in-depth with shape detection is best-effort)
- Handler exceptions are redacted before persisting
- Use schema allowlist for job type-specific payload validation
"""
from __future__ import annotations

import re
from typing import Any

_VAULT_REF_RE = re.compile(r"^vault://[0-9a-fA-F-]{36}$")

_SENSITIVE_KEYS = frozenset({
    "password", "token", "access_token", "refresh_token", "secret", "api_key",
    "authorization", "cookie", "client_secret", "private_key", "ciphertext",
    "wrapped_dek", "code", "otp", "session", "secret_ref",
})

# Common secret-like patterns for defense-in-depth detection
_SECRET_SHAPE_RE = re.compile(
    r"(?:sk-[0-9a-zA-Z]{20,}|"
    r"ghp_[0-9a-zA-Z]{36,}|"
    r"gho_[0-9a-zA-Z]{36,}|"
    r"ghu_[0-9a-zA-Z]{36,}|"
    r"ghr_[0-9a-zA-Z]{36,}|"
    r"xox[bpras]-[0-9a-zA-Z-]{20,}|"
    r"cfut_[0-9a-zA-Z_-]{20,}|"
    r"eyJ[a-zA-Z0-9_-]+\.eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+)",  # JWT
)


def is_vault_ref(value: Any) -> bool:
    """Check if a value is a valid Vault Ref (vault://<uuid>)."""
    if not isinstance(value, str):
        return False
    return bool(_VAULT_REF_RE.match(value.strip()))


def redact_payload(value: Any, *, depth: int = 0) -> Any:
    """Redact sensitive fields while preserving Vault Refs.

    Vault Refs (vault://<uuid>) are always preserved.
    Known sensitive keys are redacted to '***'.
    Best-effort secret shape detection is applied to string values.
    """
    if depth > 8:
        return "[truncated]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            # Preserve Vault Refs regardless of key name
            if is_vault_ref(v):
                out[key] = v
            elif _is_sensitive_key(key):
                out[key] = "***"
            else:
                out[key] = _redact_value(v, depth=depth + 1)
        return out
    if isinstance(value, list):
        return [_redact_value(v, depth=depth + 1) for v in value[:100]]
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000] + "…"
    return _redact_value(value, depth=depth)


def _is_sensitive_key(key: str) -> bool:
    """Check if a key name indicates sensitive content."""
    lk = key.lower()
    for s in _SENSITIVE_KEYS:
        if s in lk:
            return True
    return False


def _redact_value(value: Any, *, depth: int = 0) -> Any:
    """Redact a single value, preserving Vault Refs and detecting secret shapes."""
    if isinstance(value, dict):
        return redact_payload(value, depth=depth + 1)
    if isinstance(value, list):
        return [redact_payload(v, depth=depth + 1) for v in value[:100]]
    if isinstance(value, str):
        if is_vault_ref(value):
            return value  # Preserve Vault Ref
        if _SECRET_SHAPE_RE.search(value):
            return "***"  # Best-effort shape detection
        if len(value) > 2000:
            return value[:2000] + "…"
    return value


def redact_error(exc: BaseException) -> str:
    """Redact an exception message for safe persistence.

    Returns a stable error message with no sensitive content.
    Vault Ref patterns are preserved as they are not secrets.
    """
    msg = str(exc)
    # Redact secret-like patterns
    msg = _SECRET_SHAPE_RE.sub("***", msg)
    # Also redact any known sensitive key values
    for key in _SENSITIVE_KEYS:
        pattern = rf"(?i)({key}:?\s*)\S+"
        msg = re.sub(pattern, r"\1***", msg)
    if len(msg) > 500:
        msg = msg[:500] + "…"
    return msg


def reject_plaintext_secret(value: Any, field_name: str = "") -> str:
    """Reject a plaintext secret value.

    If the value is a string that looks like a secret (JWT, sk-*, etc.),
    raises ValueError. Vault Refs (vault://<uuid>) are allowed.
    Returns the value (unmodified) if it passes validation.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field_name}: expected string, got {type(value).__name__}")
    if is_vault_ref(value):
        return value
    if _SECRET_SHAPE_RE.search(value):
        raise ValueError(f"{field_name}: value contains secret-like pattern, use vault://<uuid> instead")
    lv = value.lower()
    for s in _SENSITIVE_KEYS:
        if s in lv and len(value) > 20:
            raise ValueError(f"{field_name}: value resembles a secret (key pattern: {s})")
    return value.strip()


def validate_no_secret_shape(value: str, field_name: str = "") -> str:
    """Validate that a string value does not contain secret-like patterns.

    Used for non-secret fields to prevent accidental secret leakage.
    Returns the trimmed value (max 2000 chars).
    """
    if not isinstance(value, str):
        return value
    if _SECRET_SHAPE_RE.search(value):
        raise ValueError(f"{field_name}: value contains a secret-like pattern (sk-*, JWT, etc.)")
    return value.strip()[:2000]