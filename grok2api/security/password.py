"""Password hashing: Argon2id for new passwords, PBKDF2 for legacy migration.

Phase 1.1 — progressive upgrade on successful login.
- New passwords: Argon2id only. PBKDF2 fallback is NOT allowed.
- Legacy verification: supports PBKDF2 with 120000 iterations.
- Upgrade: PBKDF2 → Argon2id on successful login, atomically.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from typing import Literal

log = logging.getLogger(__name__)

# ── Argon2id (required for new passwords) ─────────────────────────────────

_argon2_available = False
_DEFAULT_HASHER = None
try:
    import argon2 as _argon2

    _argon2_available = True
    _DEFAULT_HASHER = _argon2.PasswordHasher(
        time_cost=3,
        memory_cost=65536,
        parallelism=4,
        hash_len=32,
        salt_len=16,
        type=_argon2.Type.ID,
    )
except Exception as exc:
    _argon2_available = False
    _DEFAULT_HASHER = None
    log.warning("argon2-cffi not available: %s", exc)


# Exported for use by auth module
argon2_available = _argon2_available

# ── PBKDF2 (legacy compatibility only) ────────────────────────────────────

# Historical settings_store used 120000 iterations.
_PBKDF2_ITERATIONS = 120000
_PBKDF2_HASH_LEN = 32


def _pbkdf2(password: str, salt: str) -> str:
    """PBKDF2-HMAC-SHA256 — legacy algorithm only."""
    key = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        _PBKDF2_ITERATIONS,
        dklen=_PBKDF2_HASH_LEN,
    )
    return key.hex()


# ── Public API ────────────────────────────────────────────────────────────

PASSWORD_SCHEME_PBKDF2: Literal["pbkdf2"] = "pbkdf2"
PASSWORD_SCHEME_ARGON2ID: Literal["argon2id"] = "argon2id"


def hash_password(password: str) -> str:
    """Hash a new password using Argon2id.

    Returns a $argon2id$... encoded string.
    Raises RuntimeError if argon2-cffi is not available (fail closed).
    """
    if _argon2_available and _DEFAULT_HASHER is not None:
        return _DEFAULT_HASHER.hash(password)
    raise RuntimeError(
        "Argon2id is required for new passwords but argon2-cffi is not installed. "
        "Run: pip install argon2-cffi"
    )


def _detect_scheme(encoded: str) -> str | None:
    if not encoded:
        return None
    if encoded.startswith("$argon2id$"):
        return PASSWORD_SCHEME_ARGON2ID
    if encoded.startswith("$pbkdf2$"):
        return PASSWORD_SCHEME_PBKDF2
    return None


def verify_password(password: str, encoded: str) -> bool:
    """Verify a password against an encoded hash.

    Supports Argon2id and PBKDF2 (legacy) formats.
    """
    if not password or not encoded:
        return False
    scheme = _detect_scheme(encoded)

    if scheme == PASSWORD_SCHEME_ARGON2ID:
        if not _argon2_available or _DEFAULT_HASHER is None:
            log.warning("Argon2id encoded password but argon2-cffi not available")
            return False
        try:
            return _DEFAULT_HASHER.verify(encoded, password)
        except _argon2.exceptions.VerifyMismatchError:
            return False
        except Exception as exc:
            log.warning("Argon2id verify error: %s", exc)
            return False

    if scheme == PASSWORD_SCHEME_PBKDF2:
        # Format: $pbkdf2$iterations$salt$hash
        parts = encoded.split("$")
        if len(parts) == 5:
            try:
                iterations = int(parts[2])
            except (ValueError, IndexError):
                return False
            salt = parts[3]
            expected = parts[4]
            key = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                iterations,
                dklen=_PBKDF2_HASH_LEN,
            )
            return hmac.compare_digest(key.hex(), expected)
        # Old format (no iterations): $pbkdf2$salt$hash
        if len(parts) == 4:
            salt = parts[2]
            expected = parts[3]
            got = _pbkdf2(password, salt)
            return hmac.compare_digest(got, expected)

    return False


def needs_rehash(encoded: str) -> bool:
    """Check if a password hash uses the old scheme and should be upgraded."""
    if not encoded:
        return False
    scheme = _detect_scheme(encoded)
    if scheme == PASSWORD_SCHEME_PBKDF2:
        return True
    if scheme == PASSWORD_SCHEME_ARGON2ID:
        if _argon2_available and _DEFAULT_HASHER is not None:
            try:
                return _DEFAULT_HASHER.check_needs_rehash(encoded)
            except Exception:
                return False
        return False
    return False


def create_legacy_hash(password: str, salt: str | None = None) -> tuple[str, str]:
    """Create a PBKDF2 hash in the legacy format (120000 iterations).

    Returns (hash, salt) suitable for migrating existing admin passwords.
    """
    if salt is None:
        salt = secrets.token_hex(16)
    h = _pbkdf2(password, salt)
    return h, salt


def encode_legacy_for_db(password_hash: str, salt: str, iterations: int | None = None) -> str:
    """Encode a legacy PBKDF2 hash+salt into the $pbkdf2$ format for DB storage.

    Self-describing format: $pbkdf2$iterations$salt$hash
    """
    iters = str(iterations or _PBKDF2_ITERATIONS)
    return f"${PASSWORD_SCHEME_PBKDF2}${iters}${salt}${password_hash}"


def verify_legacy_format(password: str, password_hash: str, salt: str) -> bool:
    """Verify a password against the old settings store format (hash+salt)."""
    if not password or not password_hash or not salt:
        return False
    got = _pbkdf2(password, salt)
    return hmac.compare_digest(got, password_hash)