"""Small envelope-style credential vault for new provider credentials.

The legacy account table is intentionally untouched.  New integrations store a
ciphertext, nonce/key version metadata and never put the clear value in a job
payload or API response.
"""
from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass


class VaultError(RuntimeError):
    pass


def _master_key() -> str:
    return (os.getenv("GROK2API_CREDENTIAL_MASTER_KEY") or os.getenv("GROK2API_SECRET_KEY") or "").strip()


def configured() -> bool:
    return bool(_master_key())


def key_id() -> str:
    return (os.getenv("GROK2API_CREDENTIAL_KEY_ID") or "local-v1").strip()[:64] or "local-v1"


def _fernet():
    secret = _master_key()
    if not secret:
        raise VaultError("credential vault is not configured (set GROK2API_CREDENTIAL_MASTER_KEY)")
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:  # pragma: no cover - installation error
        raise VaultError("cryptography is required for credential storage") from exc
    raw = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(raw))


@dataclass(frozen=True)
class SecretEnvelope:
    ciphertext: str
    key_id: str
    version: int = 1


def seal(value: str) -> SecretEnvelope:
    if not isinstance(value, str) or not value:
        raise VaultError("secret must be a non-empty string")
    return SecretEnvelope(ciphertext=_fernet().encrypt(value.encode("utf-8")).decode("ascii"), key_id=key_id())


def reveal(ciphertext: str | None) -> str | None:
    if not ciphertext:
        return None
    try:
        return _fernet().decrypt(str(ciphertext).encode("ascii")).decode("utf-8")
    except VaultError:
        raise
    except Exception as exc:
        raise VaultError("credential cannot be decrypted with the configured key") from exc
