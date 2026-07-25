"""Authentication: bootstrap, login, session, CSRF, RBAC, audit, lockout.

Phase 1.1 production fixes:
- Argon2id fail closed
- PG blocking advisory lock for bootstrap
- CSRF: HMAC-SHA256(key=SHA256(session_token), message="omnibridge-admin-csrf-v1")
- Atomic audit (same cursor/transaction)
- Unique super_admin protection (global advisory lock)
- Login security audit events
- Error desensitization
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from grok2api.domain import rbac_repository
from grok2api.security.password import (
    encode_legacy_for_db,
    hash_password,
    needs_rehash,
    verify_password,
)
from grok2api.store.pg import connection, json_dump, pg_enabled
from grok2api.security.redaction import redact

log = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────

DEFAULT_BOOTSTRAP_USERNAME = "root"
DEFAULT_BOOTSTRAP_PASSWORD = "OmniBridge"
SESSION_TTL_HOURS = 24 * 7
SESSION_TTL_SECONDS = SESSION_TTL_HOURS * 3600
SESSION_SLIDING_MINUTES = 60
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_MINUTES = 15

# Dedicated PG advisory lock keys (32-bit)
_LOCK_BOOTSTRAP = 0x4F4D4E01  # "OMN1"
_LOCK_SUPER_ADMIN = 0x4F4D4E02  # "OMN2"
_CSRF_MESSAGE = b"omnibridge-admin-csrf-v1"


# ── Data types ─────────────────────────────────────────────────────────────


class LegacyStatus(str, Enum):
    ABSENT = "ABSENT"
    VALID = "VALID"
    INVALID = "INVALID"


@dataclass(frozen=True)
class LoginResult:
    ok: bool
    user_id: str | None = None
    session_token: str | None = None
    must_change_password: bool = False
    error: str | None = None
    csrf_token: str | None = None


@dataclass(frozen=True)
class SessionInfo:
    user_id: str
    username: str
    role: str
    must_change_password: bool
    created_at: datetime
    expires_at: datetime
    csrf_token: str | None = None
    session_token: str | None = None


# ── Helpers ────────────────────────────────────────────────────────────────


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _safe_error(_msg: str = "") -> str:
    return "Authentication failed"


# ── CSRF ───────────────────────────────────────────────────────────────────


def csrf_for_session(session_token: str) -> str:
    """Derive a CSRF token from a session token.

    HMAC-SHA256(key=SHA256(session_token), message="omnibridge-admin-csrf-v1")
    """
    key = hashlib.sha256(session_token.encode("utf-8")).digest()
    return hmac.new(key, _CSRF_MESSAGE, hashlib.sha256).hexdigest()


def validate_csrf(session_token: str, csrf_token: str | None) -> bool:
    """Validate CSRF token with constant-time comparison."""
    if not session_token or not csrf_token:
        return False
    expected = csrf_for_session(session_token)
    return hmac.compare_digest(expected, csrf_token)


# ── Bootstrap ──────────────────────────────────────────────────────────────


def _bootstrap_admin_password() -> str | None:
    secret_file = os.getenv("OMNIBRIDGE_BOOTSTRAP_ADMIN_PASSWORD_FILE", "")
    if secret_file:
        try:
            with open(secret_file, "r") as f:
                val = f.read().strip()
                if val:
                    return val
        except OSError:
            return None
    env_pw = os.getenv("OMNIBRIDGE_BOOTSTRAP_ADMIN_PASSWORD", "")
    if env_pw:
        return env_pw
    legacy_pw = os.getenv("GROK2API_ADMIN_PASSWORD", "")
    if legacy_pw:
        return legacy_pw
    return None


def _bootstrap_admin_username() -> str:
    return (
        os.getenv("OMNIBRIDGE_BOOTSTRAP_ADMIN_USERNAME", DEFAULT_BOOTSTRAP_USERNAME).strip()
        or DEFAULT_BOOTSTRAP_USERNAME
    )


def _is_valid_hex(value: str, min_len: int = 16, max_len: int = 128) -> bool:
    if not value or not isinstance(value, str):
        return False
    if not set(value.lower()).issubset(set("0123456789abcdef")):
        return False
    return min_len <= len(value) <= max_len


def _read_legacy_admin_credentials(cur: Any) -> tuple[LegacyStatus, str | None, str | None]:
    """Read legacy admin password credentials.

    Returns (status, hash, salt):
    - ABSENT: no legacy marker at all
    - VALID: complete usable hash+salt
    - INVALID: marker present but incomplete/malformed
    """
    data: dict[str, Any] | None = None
    marker_present = False

    try:
        cur.execute("SELECT value FROM app_settings WHERE key = 'admin_password'")
        row = cur.fetchone()
        if row is not None:
            marker_present = True
            data = row[0] if isinstance(row[0], dict) else {}
    except Exception:
        pass

    if data is None:
        try:
            from grok2api.admin.settings_store import _load_disk
            disk = _load_disk()
            if "admin_password_hash" in disk or "admin_password_salt" in disk:
                marker_present = True
                data = disk
        except Exception:
            pass

    if not marker_present or data is None:
        return (LegacyStatus.ABSENT, None, None)

    pw_hash = str(data.get("admin_password_hash") or "").strip()
    pw_salt = str(data.get("admin_password_salt") or "").strip()

    if not pw_hash and not pw_salt:
        # Empty marker object — treat as absent only if both empty and no other keys
        return (LegacyStatus.ABSENT, None, None)

    # Partial / malformed
    if not pw_hash or not pw_salt:
        return (LegacyStatus.INVALID, None, None)
    if not _is_valid_hex(pw_hash, min_len=32, max_len=128):
        return (LegacyStatus.INVALID, None, None)
    if not _is_valid_hex(pw_salt, min_len=16, max_len=64):
        return (LegacyStatus.INVALID, None, None)

    return (LegacyStatus.VALID, pw_hash, pw_salt)


def ensure_bootstrap_admin() -> str | None:
    """Create bootstrap admin using blocking advisory lock.

    Rules:
    - Legacy VALID → migrate hash, must_change_password=false
    - Legacy INVALID → fail closed, no default root
    - Users non-empty without root and no legacy → no bootstrap
    - Empty users + ABSENT legacy → create root/OmniBridge
    """
    if not pg_enabled():
        return None

    try:
        with connection() as conn:
            with conn.cursor() as cur:
                # Blocking advisory lock — concurrent workers wait then re-read
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_BOOTSTRAP,))

                username = _bootstrap_admin_username()
                cur.execute("SELECT id FROM users WHERE username = %s", (username,))
                existing = cur.fetchone()
                if existing:
                    return existing[0]

                status, pw_hash, pw_salt = _read_legacy_admin_credentials(cur)

                if status is LegacyStatus.INVALID:
                    log.error("Legacy admin credentials are malformed — refusing bootstrap")
                    return None

                if status is LegacyStatus.VALID and pw_hash and pw_salt:
                    user_id = str(uuid.uuid4())
                    encoded = encode_legacy_for_db(pw_hash, pw_salt)
                    cur.execute(
                        "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
                        "VALUES (%s, %s, %s, 'super_admin', false, 'active') "
                        "ON CONFLICT (username) DO NOTHING "
                        "RETURNING id",
                        (user_id, username, encoded),
                    )
                    row = cur.fetchone()
                    if row:
                        user_id = row[0]
                    else:
                        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
                        hit = cur.fetchone()
                        user_id = hit[0] if hit else user_id
                    conn.commit()
                    log.info("Existing admin migrated to user: %s", username)
                    return user_id

                # ABSENT legacy
                cur.execute("SELECT count(*) FROM users")
                count = cur.fetchone()[0]
                if count > 0:
                    return None

                pw = _bootstrap_admin_password() or DEFAULT_BOOTSTRAP_PASSWORD
                hashed = hash_password(pw)
                user_id = str(uuid.uuid4())
                cur.execute(
                    "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
                    "VALUES (%s, %s, %s, 'super_admin', true, 'active') "
                    "ON CONFLICT (username) DO NOTHING "
                    "RETURNING id",
                    (user_id, username, hashed),
                )
                row = cur.fetchone()
                if row:
                    user_id = row[0]
                else:
                    cur.execute("SELECT id FROM users WHERE username = %s", (username,))
                    hit = cur.fetchone()
                    user_id = hit[0] if hit else user_id
                conn.commit()
                log.info("Bootstrap admin created: %s (must_change_password=true)", username)
                return user_id
    except Exception as exc:
        log.warning("Bootstrap failed: %s", exc)
        return None


# ── Login ──────────────────────────────────────────────────────────────────


def _check_account_lockout(username: str) -> bool:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM users "
                    "WHERE username = %s AND locked_until IS NOT NULL AND locked_until > now()",
                    (username,),
                )
                return cur.fetchone() is not None
    except Exception:
        return False


def _record_login_attempt(cur: Any, username: str, success: bool) -> None:
    if success:
        cur.execute(
            "UPDATE users SET failed_login_attempts = 0, locked_until = NULL WHERE username = %s",
            (username,),
        )
    else:
        cur.execute(
            "UPDATE users SET failed_login_attempts = COALESCE(failed_login_attempts, 0) + 1 "
            "WHERE username = %s",
            (username,),
        )
        cur.execute(
            "SELECT failed_login_attempts FROM users WHERE username = %s",
            (username,),
        )
        row = cur.fetchone()
        if row and row[0] >= LOGIN_MAX_ATTEMPTS:
            lock_until = datetime.now(timezone.utc) + timedelta(minutes=LOGIN_LOCKOUT_MINUTES)
            cur.execute(
                "UPDATE users SET locked_until = %s, failed_login_attempts = 0 WHERE username = %s",
                (lock_until, username),
            )


def _upgrade_password_hash(cur: Any, user_id: str, password: str) -> None:
    cur.execute("SELECT password_hash FROM users WHERE id = %s FOR UPDATE", (user_id,))
    row = cur.fetchone()
    if not row:
        return
    current_hash = row[0]
    if needs_rehash(current_hash):
        new_hash = hash_password(password)
        cur.execute(
            "UPDATE users SET password_hash = %s, updated_at = now() WHERE id = %s",
            (new_hash, user_id),
        )


def login(username: str | None, password: str, ip: str | None = None) -> LoginResult:
    """Authenticate and create a session. All writes in one transaction."""
    if not password:
        return LoginResult(ok=False, error=_safe_error())

    if not username or not username.strip():
        username = _bootstrap_admin_username()
    username = username.strip()

    if _check_account_lockout(username):
        # Audit locked attempt if possible
        try:
            with connection() as conn:
                with conn.cursor() as cur:
                    _atomic_audit(
                        cur, None, "login.locked",
                        target_type="user", target_id=username, ok=False, ip=ip,
                    )
                    conn.commit()
        except Exception:
            pass
        return LoginResult(ok=False, error="Account is temporarily locked")

    if not pg_enabled():
        return LoginResult(ok=False, error=_safe_error())

    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, password_hash, role, must_change_password, status "
                    "FROM users WHERE username = %s",
                    (username,),
                )
                row = cur.fetchone()
                if not row:
                    _record_login_attempt(cur, username, False)
                    _atomic_audit(
                        cur, None, "login.failed",
                        target_type="user", target_id=username, ok=False, ip=ip,
                    )
                    conn.commit()
                    return LoginResult(ok=False, error=_safe_error())

                user_id = row[0]
                password_hash = row[1]
                must_change = bool(row[3])
                status = row[4]

                if status != "active":
                    _atomic_audit(
                        cur, user_id, "login.disabled",
                        target_type="user", target_id=username, ok=False, ip=ip,
                    )
                    conn.commit()
                    return LoginResult(ok=False, error="Account is disabled")

                if not verify_password(password, password_hash):
                    _record_login_attempt(cur, username, False)
                    _atomic_audit(
                        cur, user_id, "login.failed",
                        target_type="user", target_id=username, ok=False, ip=ip,
                    )
                    conn.commit()
                    return LoginResult(ok=False, error=_safe_error())

                _record_login_attempt(cur, username, True)

                if needs_rehash(password_hash):
                    _upgrade_password_hash(cur, user_id, password)

                session_token = secrets.token_urlsafe(32)
                token_hash = _hash_token(session_token)
                expires_at = datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)
                cur.execute(
                    "INSERT INTO admin_sessions (id, user_id, token_hash, expires_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (str(uuid.uuid4()), user_id, token_hash, expires_at),
                )

                _atomic_audit(
                    cur, user_id, "login.success",
                    target_type="user", target_id=username, ok=True, ip=ip,
                )

                conn.commit()
                return LoginResult(
                    ok=True,
                    user_id=user_id,
                    session_token=session_token,
                    must_change_password=must_change,
                    csrf_token=csrf_for_session(session_token),
                )
    except Exception:
        log.warning("Login failed")
        return LoginResult(ok=False, error=_safe_error())


# ── Session Management ────────────────────────────────────────────────────


def get_session(token: str | None) -> SessionInfo | None:
    """Validate a session token with sliding refresh."""
    if not token:
        return None
    token_hash = _hash_token(token)

    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT s.user_id, s.expires_at, s.revoked_at, s.created_at, "
                    "u.username, u.role, u.must_change_password, u.status "
                    "FROM admin_sessions s JOIN users u ON u.id = s.user_id "
                    "WHERE s.token_hash = %s",
                    (token_hash,),
                )
                row = cur.fetchone()
                if not row:
                    return None

                user_id = row[0]
                expires_at = row[1]
                revoked_at = row[2]
                created_at = row[3]
                username = row[4]
                role = row[5]
                must_change = bool(row[6])
                status = row[7]

                if revoked_at is not None:
                    return None

                now = datetime.now(timezone.utc)
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at < now:
                    return None

                if status != "active":
                    return None

                sliding_threshold = expires_at - timedelta(minutes=SESSION_SLIDING_MINUTES)
                if now > sliding_threshold:
                    new_expires = now + timedelta(hours=SESSION_TTL_HOURS)
                    cur.execute(
                        "UPDATE admin_sessions SET expires_at = %s WHERE token_hash = %s",
                        (new_expires, token_hash),
                    )
                    conn.commit()
                    expires_at = new_expires

                return SessionInfo(
                    user_id=user_id,
                    username=username,
                    role=role,
                    must_change_password=must_change,
                    created_at=created_at,
                    expires_at=expires_at,
                    csrf_token=csrf_for_session(token),
                    session_token=token,
                )
    except Exception:
        return None


def revoke_session(token: str | None) -> bool:
    if not token:
        return False
    token_hash = _hash_token(token)
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE admin_sessions SET revoked_at = now() "
                    "WHERE token_hash = %s AND revoked_at IS NULL",
                    (token_hash,),
                )
                affected = cur.rowcount
                conn.commit()
                return affected > 0
    except Exception:
        return False


def revoke_all_user_sessions(user_id: str) -> bool:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE admin_sessions SET revoked_at = now() "
                    "WHERE user_id = %s AND revoked_at IS NULL",
                    (user_id,),
                )
                conn.commit()
                return True
    except Exception:
        return False


# ── Password Change ────────────────────────────────────────────────────────


def change_password(
    user_id: str, current_password: str, new_password: str, ip: str | None = None
) -> tuple[bool, str | None]:
    if not new_password or len(new_password) < 4:
        return False, "New password must be at least 4 characters"
    if current_password == new_password:
        return False, "New password must be different from current password"

    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT password_hash FROM users WHERE id = %s", (user_id,))
                row = cur.fetchone()
                if not row:
                    return False, "User not found"
                if not verify_password(current_password, row[0]):
                    return False, "Current password is incorrect"

                new_hash = hash_password(new_password)
                cur.execute(
                    "UPDATE users SET password_hash = %s, must_change_password = false, "
                    "updated_at = now() WHERE id = %s",
                    (new_hash, user_id),
                )
                _atomic_audit(
                    cur, user_id, "change_password",
                    target_type="user", target_id=user_id, ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "Password change failed"


# ── Atomic Audit ───────────────────────────────────────────────────────────


def _atomic_audit(
    cur: Any,
    actor_user_id: str | None,
    action: str,
    *,
    target_type: str | None = None,
    target_id: str | None = None,
    project_id: str | None = None,
    ok: bool = True,
    detail: dict[str, Any] | None = None,
    ip: str | None = None,
) -> None:
    """Write audit event on the caller's cursor (same transaction)."""
    payload = json_dump(redact(detail or {}))
    safe_ip = str(ip or "")[:80] or None
    cur.execute(
        "INSERT INTO audit_events "
        "(actor_user_id, action, target_type, target_id, project_id, ok, detail, ip) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)",
        (
            actor_user_id,
            str(action)[:120],
            target_type,
            target_id,
            project_id,
            ok,
            payload,
            safe_ip,
        ),
    )


# ── Super_admin protection helpers ─────────────────────────────────────────


def _lock_super_admin_guard(cur: Any) -> None:
    """Acquire a dedicated advisory lock for super_admin mutations.

    Must be held for the duration of the transaction that may change
    the set of active super_admins.
    """
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_SUPER_ADMIN,))


def _count_other_active_super_admins(cur: Any, exclude_id: str) -> int:
    # Lock all active super_admin rows in a stable order to prevent races
    cur.execute(
        "SELECT id FROM users WHERE role = 'super_admin' AND status = 'active' "
        "ORDER BY id FOR UPDATE"
    )
    rows = cur.fetchall()
    return sum(1 for r in rows if r[0] != exclude_id)


# ── User Management ────────────────────────────────────────────────────────


def create_user(
    actor_id: str,
    username: str,
    password: str,
    role: str = "viewer",
    ip: str | None = None,
) -> tuple[bool, str | None, str | None]:
    if not username or len(username) < 2:
        return False, "Username must be at least 2 characters", None
    if not password or len(password) < 4:
        return False, "Password must be at least 4 characters", None
    if role not in ("super_admin", "admin", "operator", "viewer"):
        return False, "Invalid role", None

    if role == "super_admin":
        principal = rbac_repository.build_principal(actor_id)
        if not principal or principal.role != "super_admin":
            return False, "Only super_admin can create super_admin users", None

    try:
        hashed = hash_password(password)
        user_id = str(uuid.uuid4())
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
                    "VALUES (%s, %s, %s, %s, true, 'active')",
                    (user_id, username, hashed, role),
                )
                _atomic_audit(
                    cur, actor_id, "create_user",
                    target_type="user", target_id=user_id, ok=True,
                    detail={"username": username, "role": role}, ip=ip,
                )
                conn.commit()
                return True, None, user_id
    except Exception:
        return False, "User creation failed", None


def update_user(
    actor_id: str,
    target_user_id: str,
    *,
    role: str | None = None,
    status: str | None = None,
    ip: str | None = None,
) -> tuple[bool, str | None]:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                _lock_super_admin_guard(cur)
                cur.execute(
                    "SELECT role, status FROM users WHERE id = %s FOR UPDATE",
                    (target_user_id,),
                )
                row = cur.fetchone()
                if not row:
                    return False, "User not found"

                current_role, current_status = row[0], row[1]
                demoting = (
                    current_role == "super_admin"
                    and current_status == "active"
                    and (
                        (role is not None and role != "super_admin")
                        or (status is not None and status != "active")
                    )
                )
                if demoting:
                    other = _count_other_active_super_admins(cur, target_user_id)
                    if other == 0:
                        return False, "Cannot remove the last active super_admin"

                updates: list[str] = []
                params: list[Any] = []
                if role is not None:
                    updates.append("role = %s")
                    params.append(role)
                if status is not None:
                    updates.append("status = %s")
                    params.append(status)
                if not updates:
                    return False, "No changes specified"
                updates.append("updated_at = now()")
                params.append(target_user_id)

                cur.execute(
                    f"UPDATE users SET {', '.join(updates)} WHERE id = %s",
                    params,
                )
                _atomic_audit(
                    cur, actor_id, "update_user",
                    target_type="user", target_id=target_user_id, ok=True,
                    detail={"role": role, "status": status}, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "User update failed"


def delete_user(
    actor_id: str, target_user_id: str, ip: str | None = None
) -> tuple[bool, str | None]:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                _lock_super_admin_guard(cur)
                cur.execute(
                    "SELECT role, status FROM users WHERE id = %s FOR UPDATE",
                    (target_user_id,),
                )
                row = cur.fetchone()
                if not row:
                    return False, "User not found"

                if row[0] == "super_admin" and row[1] == "active":
                    other = _count_other_active_super_admins(cur, target_user_id)
                    if other == 0:
                        return False, "Cannot delete the last active super_admin"

                cur.execute("DELETE FROM users WHERE id = %s", (target_user_id,))
                _atomic_audit(
                    cur, actor_id, "delete_user",
                    target_type="user", target_id=target_user_id, ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "User deletion failed"


# ── Project Management ─────────────────────────────────────────────────────


def create_project(
    actor_id: str,
    name: str,
    owner_user_id: str | None = None,
    ip: str | None = None,
) -> tuple[bool, str | None, str | None]:
    if not name or len(name) < 2:
        return False, "Project name must be at least 2 characters", None
    try:
        project_id = str(uuid.uuid4())
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO projects (id, name, owner_user_id) VALUES (%s, %s, %s)",
                    (project_id, name, owner_user_id),
                )
                _atomic_audit(
                    cur, actor_id, "create_project",
                    target_type="project", target_id=project_id, ok=True,
                    detail={"name": name}, ip=ip,
                )
                conn.commit()
                return True, None, project_id
    except Exception:
        return False, "Project creation failed", None


def delete_project(
    actor_id: str, project_id: str, ip: str | None = None
) -> tuple[bool, str | None]:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM projects WHERE id = %s", (project_id,))
                if cur.rowcount == 0:
                    return False, "Project not found"
                _atomic_audit(
                    cur, actor_id, "delete_project",
                    target_type="project", target_id=project_id, ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "Project deletion failed"


# ── Role Management ────────────────────────────────────────────────────────


def create_role(
    actor_id: str, name: str, ip: str | None = None
) -> tuple[bool, str | None, str | None]:
    if not name or len(name) < 2:
        return False, "Role name must be at least 2 characters", None
    try:
        role_id = str(uuid.uuid4())
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO roles (id, name) VALUES (%s, %s)", (role_id, name)
                )
                _atomic_audit(
                    cur, actor_id, "create_role",
                    target_type="role", target_id=role_id, ok=True,
                    detail={"name": name}, ip=ip,
                )
                conn.commit()
                return True, None, role_id
    except Exception:
        return False, "Role creation failed", None


def delete_role(
    actor_id: str, role_id: str, ip: str | None = None
) -> tuple[bool, str | None]:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name FROM roles WHERE id = %s FOR UPDATE", (role_id,)
                )
                row = cur.fetchone()
                if not row:
                    return False, "Role not found"
                if row[0] in ("super_admin", "admin", "operator", "viewer"):
                    return False, "Cannot delete built-in role"
                cur.execute("DELETE FROM roles WHERE id = %s", (role_id,))
                _atomic_audit(
                    cur, actor_id, "delete_role",
                    target_type="role", target_id=role_id, ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "Role deletion failed"


# ── Permission Management ──────────────────────────────────────────────────


def add_permission_to_role(
    actor_id: str, role_id: str, permission_id: str, ip: str | None = None
) -> tuple[bool, str | None]:
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO role_permissions (role_id, permission_id) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (role_id, permission_id),
                )
                _atomic_audit(
                    cur, actor_id, "add_permission_to_role",
                    target_type="role_permission",
                    target_id=f"{role_id}:{permission_id}", ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "Failed to add permission"


def remove_permission_from_role(
    actor_id: str, role_id: str, permission_id: str, ip: str | None = None
) -> tuple[bool, str | None]:
    """Remove a permission from a role.

    Protects the built-in super_admin role: its permissions cannot be removed.
    """
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name FROM roles WHERE id = %s FOR UPDATE", (role_id,)
                )
                row = cur.fetchone()
                if not row:
                    return False, "Role not found"
                if row[0] == "super_admin":
                    return False, "Cannot remove permissions from built-in super_admin role"

                cur.execute(
                    "DELETE FROM role_permissions WHERE role_id = %s AND permission_id = %s",
                    (role_id, permission_id),
                )
                _atomic_audit(
                    cur, actor_id, "remove_permission_from_role",
                    target_type="role_permission",
                    target_id=f"{role_id}:{permission_id}", ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "Failed to remove permission"


# ── API Key Management ─────────────────────────────────────────────────────


def create_api_key(
    actor_id: str,
    name: str,
    project_id: str | None = None,
    ip: str | None = None,
) -> tuple[bool, str | None, str | None, str | None]:
    if not name:
        return False, "Key name is required", None, None
    try:
        key_id = str(uuid.uuid4())
        raw_key = f"omb_{secrets.token_urlsafe(32)}"
        prefix = raw_key[:12]
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO api_keys (id, name, prefix, key_hash, project_id) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (key_id, name, prefix, key_hash, project_id),
                )
                _atomic_audit(
                    cur, actor_id, "create_api_key",
                    target_type="api_key", target_id=key_id, ok=True,
                    detail={"name": name, "project_id": project_id}, ip=ip,
                )
                conn.commit()
                return True, None, key_id, raw_key
    except Exception:
        return False, "API key creation failed", None, None


def delete_api_key(
    actor_id: str, key_id: str, ip: str | None = None
) -> tuple[bool, str | None]:
    """Delete an API key with atomic audit in the same transaction."""
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM api_keys WHERE id = %s", (key_id,))
                if cur.rowcount == 0:
                    return False, "API key not found"
                _atomic_audit(
                    cur, actor_id, "delete_api_key",
                    target_type="api_key", target_id=key_id, ok=True, ip=ip,
                )
                conn.commit()
                return True, None
    except Exception:
        return False, "API key deletion failed"
