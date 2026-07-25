"""Additive public/admin-v2 APIs for the provider expansion.

Routes are deliberately separate from the legacy admin router so the old static
console and Grok account APIs remain operational during the Vue migration.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from grok2api.admin.admin_routes import require_admin
from grok2api.features import openai_runtime_enabled
from grok2api.security import auth as auth_module
from grok2api.domain import rbac_repository
from grok2api.providers.base import ModelSpec, ProviderUnavailable
from grok2api.providers.openai import repository as openai_repository
from grok2api.providers.openai.runtime import provider as openai_provider

public_router = APIRouter(tags=["providers"])
admin_router = APIRouter(prefix="/admin/api/v2", tags=["admin-v2"])


class OpenAIAccountImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=320)
    access_token: str | None = Field(default=None, min_length=1)
    refresh_token: str | None = Field(default=None, min_length=1)
    expires_at: float | str | None = None
    account_id: str | None = Field(default=None, max_length=200)
    account_type: str = Field(default="oauth", pattern="^(oauth|session|protocol)$")
    plan_type: str | None = Field(default=None, max_length=80)
    enabled: bool = True
    group_id: str | None = Field(default=None, max_length=120)
    proxy_binding: str | None = Field(default=None, max_length=500)
    tags: list[str] = Field(default_factory=list, max_length=50)
    metadata: dict[str, Any] = Field(default_factory=dict)
    quota_snapshot: dict[str, Any] = Field(default_factory=dict)


class OutlookProvisionRequest(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=200)
    verified_domain: str = Field(min_length=3, max_length=255)
    pool_id: str = Field(min_length=1, max_length=120)
    name_prefix: str = Field(min_length=1, max_length=63)
    start_index: int = Field(default=1, ge=0)
    count: int = Field(default=1, ge=1, le=1000)
    request_key: str = Field(min_length=8, max_length=200)
    dry_run: bool = True
    profile: dict[str, Any] = Field(default_factory=dict)


class ModelUpsert(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    upstream_id: str | None = Field(default=None, max_length=200)
    display_name: str | None = Field(default=None, max_length=200)
    capabilities: set[str] = Field(default_factory=lambda: {"chat"})
    priority: int = Field(default=100, ge=0, le=10000)
    enabled: bool = True


# ── Auth V2 schemas ────────────────────────────────────────────────────────


class LoginV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str | None = Field(default=None, max_length=120)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=4, max_length=256)


class CreateUserV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=2, max_length=120)
    password: str = Field(min_length=4, max_length=256)
    role: str = Field(default="viewer", pattern="^(super_admin|admin|operator|viewer)$")


class UpdateUserV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str | None = Field(default=None, pattern="^(super_admin|admin|operator|viewer)$")
    status: str | None = Field(default=None, pattern="^(active|disabled|inactive)$")


class CreateProjectV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=200)
    owner_user_id: str | None = Field(default=None, max_length=200)


class CreateRoleV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=120)


class AddPermissionV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permission_id: str = Field(min_length=1, max_length=200)


class CreateApiKeyV2Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    project_id: str | None = Field(default=None, max_length=200)


# ── Auth V2 helpers ────────────────────────────────────────────────────────


def _client_ip(request: Request) -> str | None:
    try:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff[:80]
        if request.client and request.client.host:
            return str(request.client.host)[:80]
    except Exception:
        pass
    return None


def _extract_session_token(request: Request) -> str | None:
    """Extract session token from header, bearer, or cookie."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    token = request.headers.get("x-admin-token") or request.headers.get("x-session-token")
    if token:
        return token
    cookie = request.cookies.get("session_token") or request.cookies.get("admin_session")
    if cookie:
        return cookie
    return None


def _is_mutation_method(request: Request) -> bool:
    return request.method in ("POST", "PUT", "PATCH", "DELETE")


def _auth_via_header_or_bearer(request: Request) -> bool:
    """True when the client explicitly authenticates via Header/Bearer."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and auth[7:].strip():
        return True
    if request.headers.get("x-admin-token") or request.headers.get("x-session-token"):
        return True
    return False


def require_admin_v2(request: Request) -> auth_module.SessionInfo:
    """Dependency: require valid admin session via new auth module.

    CSRF is required only for cookie-only authentication on mutating methods.
    Explicit Header/Bearer authentication does not require CSRF.
    """
    token = _extract_session_token(request)
    session = auth_module.get_session(token)
    if session is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    cookie_token = request.cookies.get("session_token") or request.cookies.get("admin_session")
    cookie_only = bool(cookie_token) and not _auth_via_header_or_bearer(request)
    if cookie_only and _is_mutation_method(request):
        csrf_header = request.headers.get("x-csrf-token")
        if not csrf_header or not auth_module.validate_csrf(token or "", csrf_header):
            raise HTTPException(status_code=403, detail="CSRF validation failed")

    return session


def require_permission(permission: str):
    """Dependency factory: require a specific permission."""
    def _check(session: auth_module.SessionInfo = Depends(require_admin_v2)) -> auth_module.SessionInfo:
        principal = rbac_repository.build_principal(session.user_id)
        if not principal:
            raise HTTPException(status_code=403, detail="Access denied")
        from grok2api.domain.rbac import allows
        if not allows(principal, permission):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        if principal.must_change_password and not permission.startswith("auth."):
            raise HTTPException(status_code=403, detail="Password change required")
        return session
    return _check


# ═══════════════════════════════════════════════════════════════════════════
# Auth V2 routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.post("/auth/login")
def login_v2(body: LoginV2Body, request: Request):
    """Authenticate with username+password and get a session token.

    Also sets an HttpOnly session cookie and returns a CSRF token so that
    cookie-based browser clients can perform mutating requests safely.
    """
    from fastapi.responses import JSONResponse

    result = auth_module.login(body.username, body.password, ip=_client_ip(request))
    if not result.ok:
        raise HTTPException(status_code=401, detail=result.error or "Authentication failed")

    csrf = result.csrf_token or auth_module.csrf_for_session(result.session_token or "")
    payload = {
        "ok": True,
        "session_token": result.session_token,
        "csrf_token": csrf,
        "must_change_password": result.must_change_password,
        "user_id": result.user_id,
    }
    response = JSONResponse(content=payload)
    secure = (os.getenv("OMNIBRIDGE_COOKIE_SECURE") or "0").strip().lower() in {"1", "true", "yes", "on"}
    response.set_cookie(
        key="session_token",
        value=result.session_token or "",
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/admin",
        max_age=auth_module.SESSION_TTL_SECONDS,
    )
    return response


@admin_router.get("/auth/session")
def session_v2(session: auth_module.SessionInfo = Depends(require_admin_v2)):
    """Get current session info."""
    return {
        "ok": True,
        "user_id": session.user_id,
        "username": session.username,
        "role": session.role,
        "must_change_password": session.must_change_password,
        "created_at": session.created_at.isoformat(),
        "expires_at": session.expires_at.isoformat(),
        "csrf_token": session.csrf_token,
    }


@admin_router.post("/auth/change-password")
def change_password_v2(body: ChangePasswordV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_admin_v2)):
    """Change password for the current user."""
    ok, err = auth_module.change_password(session.user_id, body.current_password, body.new_password, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Password change failed")
    return {"ok": True}


@admin_router.post("/auth/logout")
def logout_v2(request: Request, session: auth_module.SessionInfo = Depends(require_admin_v2)):
    """Revoke the current session and clear the session cookie."""
    from fastapi.responses import JSONResponse

    token = _extract_session_token(request)
    auth_module.revoke_session(token)
    response = JSONResponse(content={"ok": True})
    response.delete_cookie(key="session_token", path="/admin")
    return response


# ═══════════════════════════════════════════════════════════════════════════
# User management routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.get("/users")
def list_users(session: auth_module.SessionInfo = Depends(require_permission("users.read"))):
    """List all users. No SQL/code details exposed on error."""
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, username, role, must_change_password, status, created_at, updated_at "
                    "FROM users ORDER BY created_at DESC"
                )
                return {"data": [{"id": r[0], "username": r[1], "role": r[2],
                                  "must_change_password": bool(r[3]), "status": r[4]} for r in cur.fetchall()]}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.post("/users", status_code=201)
def create_user_v2(body: CreateUserV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_permission("users.write"))):
    """Create a new user."""
    ok, err, user_id = auth_module.create_user(session.user_id, body.username, body.password, body.role, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "User creation failed")
    return {"ok": True, "user_id": user_id}


@admin_router.get("/users/{user_id}")
def get_user_v2(user_id: str, session: auth_module.SessionInfo = Depends(require_permission("users.read"))):
    """Get user details."""
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, username, role, must_change_password, status, created_at, updated_at "
                    "FROM users WHERE id = %s", (user_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="User not found")
                return {"id": row[0], "username": row[1], "role": row[2],
                        "must_change_password": bool(row[3]), "status": row[4]}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.patch("/users/{user_id}")
def update_user_v2(user_id: str, body: UpdateUserV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_permission("users.write"))):
    """Update a user's role or status."""
    ok, err = auth_module.update_user(session.user_id, user_id, role=body.role, status=body.status, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "User update failed")
    return {"ok": True}


@admin_router.delete("/users/{user_id}")
def delete_user_v2(user_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("users.write"))):
    """Delete a user."""
    ok, err = auth_module.delete_user(session.user_id, user_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "User deletion failed")
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════
# Project management routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.get("/projects")
def list_projects(session: auth_module.SessionInfo = Depends(require_permission("projects.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT p.id, p.name, p.owner_user_id, p.created_at, "
                    "(SELECT count(*) FROM project_members pm WHERE pm.project_id = p.id) as member_count "
                    "FROM projects p ORDER BY p.created_at DESC")
                return {"data": [{"id": r[0], "name": r[1], "owner_user_id": r[2], "member_count": r[4]} for r in cur.fetchall()]}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.post("/projects", status_code=201)
def create_project_v2(body: CreateProjectV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_permission("projects.write"))):
    ok, err, project_id = auth_module.create_project(session.user_id, body.name, body.owner_user_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Project creation failed")
    return {"ok": True, "project_id": project_id}


@admin_router.get("/projects/{project_id}")
def get_project_v2(project_id: str, session: auth_module.SessionInfo = Depends(require_permission("projects.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT p.id, p.name, p.owner_user_id, p.created_at, "
                    "(SELECT json_agg(json_build_object('user_id', pm.user_id, 'role', pm.role)) "
                    " FROM project_members pm WHERE pm.project_id = p.id) as members "
                    "FROM projects p WHERE p.id = %s", (project_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Project not found")
                return {"id": row[0], "name": row[1], "owner_user_id": row[2], "members": row[4] or []}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.delete("/projects/{project_id}")
def delete_project_v2(project_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("projects.write"))):
    ok, err = auth_module.delete_project(session.user_id, project_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Project deletion failed")
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════
# Role management routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.get("/roles")
def list_roles(session: auth_module.SessionInfo = Depends(require_permission("roles.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT r.id, r.name, "
                    "(SELECT json_agg(p.name) FROM role_permissions rp "
                    " JOIN permissions p ON p.id = rp.permission_id WHERE rp.role_id = r.id) as permissions "
                    "FROM roles r ORDER BY r.name")
                return {"data": [{"id": r[0], "name": r[1], "permissions": r[2] or []} for r in cur.fetchall()]}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.post("/roles", status_code=201)
def create_role_v2(body: CreateRoleV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_permission("roles.write"))):
    ok, err, role_id = auth_module.create_role(session.user_id, body.name, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Role creation failed")
    return {"ok": True, "role_id": role_id}


@admin_router.get("/roles/{role_id}")
def get_role_v2(role_id: str, session: auth_module.SessionInfo = Depends(require_permission("roles.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT r.id, r.name, "
                    "(SELECT json_agg(json_build_object('id', p.id, 'name', p.name)) "
                    " FROM role_permissions rp JOIN permissions p ON p.id = rp.permission_id WHERE rp.role_id = r.id) as permissions "
                    "FROM roles r WHERE r.id = %s", (role_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Role not found")
                return {"id": row[0], "name": row[1], "permissions": row[2] or []}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.delete("/roles/{role_id}")
def delete_role_v2(role_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("roles.write"))):
    ok, err = auth_module.delete_role(session.user_id, role_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Role deletion failed")
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════
# Permission management routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.get("/permissions")
def list_permissions(session: auth_module.SessionInfo = Depends(require_permission("roles.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name FROM permissions ORDER BY name")
                return {"data": [{"id": r[0], "name": r[1]} for r in cur.fetchall()]}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.post("/roles/{role_id}/permissions")
def add_permission_v2(role_id: str, body: AddPermissionV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_permission("roles.write"))):
    ok, err = auth_module.add_permission_to_role(session.user_id, role_id, body.permission_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Failed to add permission")
    return {"ok": True}


@admin_router.delete("/roles/{role_id}/permissions/{permission_id}")
def remove_permission_v2(role_id: str, permission_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("roles.write"))):
    ok, err = auth_module.remove_permission_from_role(session.user_id, role_id, permission_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Failed to remove permission")
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════
# API Key management routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.get("/api-keys")
def list_api_keys_v2(session: auth_module.SessionInfo = Depends(require_permission("accounts.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, name, prefix, enabled, project_id, created_at, last_used_at, request_count, note "
                    "FROM api_keys ORDER BY created_at DESC")
                return {"data": [{"id": r[0], "name": r[1], "prefix": r[2], "enabled": bool(r[3]),
                                  "project_id": r[4], "request_count": r[7], "note": r[8]} for r in cur.fetchall()]}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.post("/api-keys", status_code=201)
def create_api_key_v2(body: CreateApiKeyV2Body, request: Request, session: auth_module.SessionInfo = Depends(require_permission("accounts.write"))):
    ok, err, key_id, raw_key = auth_module.create_api_key(session.user_id, body.name, body.project_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err or "API key creation failed")
    return {"ok": True, "key_id": key_id, "raw_key": raw_key, "prefix": raw_key[:12] if raw_key else None}


@admin_router.delete("/api-keys/{key_id}")
def delete_api_key_v2(key_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("accounts.write"))):
    ok, err = auth_module.delete_api_key(session.user_id, key_id, ip=_client_ip(request))
    if not ok:
        status = 404 if err and "not found" in err.lower() else 400
        raise HTTPException(status_code=status, detail=err or "API key deletion failed")
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════
# Audit routes
# ═══════════════════════════════════════════════════════════════════════════


@admin_router.get("/audit")
def list_audit_events(limit: int = 100, offset: int = 0, session: auth_module.SessionInfo = Depends(require_permission("audit.read"))):
    from grok2api.store.pg import connection
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, created_at, actor_user_id, action, target_type, target_id, project_id, ok "
                    "FROM audit_events ORDER BY id DESC LIMIT %s OFFSET %s",
                    (min(limit, 1000), max(0, offset)))
                return {"data": [{"id": r[0], "actor_user_id": r[2], "action": r[3],
                                  "target_type": r[4], "target_id": r[5], "ok": bool(r[7])} for r in cur.fetchall()]}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


# ═══════════════════════════════════════════════════════════════════════════
# Bootstrap
# ═══════════════════════════════════════════════════════════════════════════


def bootstrap_admin_on_startup() -> None:
    """Call during app startup to ensure bootstrap admin exists."""
    auth_module.ensure_bootstrap_admin()


@admin_router.get("/openai/accounts")
def list_openai_accounts(_: str = Depends(require_admin)):
    return {"data": openai_repository.list_accounts()}


@admin_router.post("/openai/accounts", status_code=201)
def import_openai_account(body: OpenAIAccountImport, _: str = Depends(require_admin)):
    try:
        return openai_repository.save_account(body.model_dump())
    except (ValueError, RuntimeError):
        raise HTTPException(status_code=400, detail="Account import failed")


@admin_router.post("/openai/accounts/import")
def import_openai_accounts(body: list[OpenAIAccountImport], _: str = Depends(require_admin)):
    if not body:
        raise HTTPException(status_code=400, detail="At least one account is required")
    if len(body) > 500:
        raise HTTPException(status_code=400, detail="Too many accounts per request")
    imported: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for index, item in enumerate(body):
        try:
            imported.append(openai_repository.save_account(item.model_dump()))
        except (ValueError, RuntimeError):
            errors.append({"index": index, "email": item.email})
    return {"imported": imported, "errors": errors, "count": len(imported)}


@admin_router.post("/mail/outlook/provision/preview")
def preview_outlook_provision(body: OutlookProvisionRequest, _: str = Depends(require_admin)):
    from grok2api.mail.outlook_provisioning import preview
    return {"dry_run": True, "items": preview(domain=body.verified_domain, prefix=body.name_prefix, start_index=body.start_index, count=body.count)}


@admin_router.post("/mail/outlook/provision/jobs", status_code=202)
def create_outlook_provision_job(body: OutlookProvisionRequest, _: str = Depends(require_admin)):
    if body.dry_run:
        raise HTTPException(status_code=400, detail="set dry_run=false after reviewing preview")
    from grok2api.mail.outlook_provisioning import create_job, preview
    items = preview(domain=body.verified_domain, prefix=body.name_prefix, start_index=body.start_index, count=body.count)
    return create_job(tenant_id=body.tenant_id, domain=body.verified_domain, pool_id=body.pool_id, request_key=body.request_key, items=items, profile=body.profile)


@admin_router.get("/mail/outlook/provision/jobs/{job_id}")
def get_outlook_provision_job(job_id: str, _: str = Depends(require_admin)):
    from grok2api.mail.outlook_provisioning import get_job
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Provisioning job not found")
    return job


@admin_router.post("/mail/outlook/provision/jobs/{job_id}/{action}")
def control_outlook_provision_job(job_id: str, action: str, _: str = Depends(require_admin)):
    mapping = {"pause": "paused", "resume": "queued", "cancel": "cancelled"}
    if action not in mapping:
        raise HTTPException(status_code=404, detail="Unknown provisioning action")
    from grok2api.mail.outlook_provisioning import set_job_status
    if not set_job_status(job_id, mapping[action]):
        raise HTTPException(status_code=404, detail="Provisioning job not found")
    return {"id": job_id, "status": mapping[action]}


@admin_router.get("/openai/models")
def list_openai_models(_: str = Depends(require_admin)):
    return {"data": [spec.__dict__ | {"capabilities": sorted(spec.capabilities)} for spec in openai_repository.list_models()]}


@admin_router.put("/openai/models/{model_id}")
def put_openai_model(model_id: str, body: ModelUpsert, _: str = Depends(require_admin)):
    if body.id != model_id:
        raise HTTPException(status_code=400, detail="model id in path and body must match")
    spec = ModelSpec(id=body.id, provider="openai", upstream_id=body.upstream_id or body.id, display_name=body.display_name, capabilities=frozenset(body.capabilities), priority=body.priority, enabled=body.enabled)
    try:
        openai_repository.upsert_model(spec)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return {"id": spec.id, "provider": spec.provider, "capabilities": sorted(spec.capabilities)}


@public_router.get("/openai/v1/models")
async def openai_models(request: Request):
    from grok2api.app import require_api_key
    await require_api_key(request.headers.get("authorization"), request.headers.get("x-api-key"))
    if not openai_runtime_enabled():
        raise HTTPException(status_code=404, detail="OpenAI runtime is disabled")
    import time
    now = int(time.time())
    return {"object": "list", "data": [{"id": s.id, "object": "model", "created": now, "owned_by": "openai", "capabilities": sorted(s.capabilities)} for s in openai_repository.list_models() if s.enabled]}


@public_router.post("/openai/v1/chat/completions")
async def openai_chat(payload: dict[str, Any], request: Request):
    from grok2api.app import require_api_key
    await require_api_key(request.headers.get("authorization"), request.headers.get("x-api-key"))
    if not openai_runtime_enabled():
        raise HTTPException(status_code=404, detail="OpenAI runtime is disabled")
    if not isinstance(payload.get("messages"), list) or not payload["messages"]:
        raise HTTPException(status_code=400, detail="messages is required")
    try:
        from grok2api.domain.routing.router import resolve
        route = resolve(model_id=payload.get("model"), explicit_provider="openai", capability="chat")
        return await openai_provider.chat_response(payload, model=route.model)
    except ProviderUnavailable as exc:
        raise HTTPException(status_code=503, detail={"code": getattr(exc, "code", "provider_unavailable"), "message": str(exc)}) from exc


@public_router.post("/grok/v1/chat/completions")
async def grok_chat(payload: dict[str, Any], request: Request):
    """Explicit legacy-provider path without duplicating the mature Grok runtime."""
    from grok2api.app import ChatCompletionRequest, chat_completions, require_api_key
    api_key = await require_api_key(request.headers.get("authorization"), request.headers.get("x-api-key"))
    return await chat_completions(ChatCompletionRequest.model_validate(payload), request, api_key)

# ═══════════════════════════════════════════════════════════════════════════
# Vault V2 metadata API (no plaintext reveal endpoint)
# ═══════════════════════════════════════════════════════════════════════════


class VaultStoreBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: SecretStr
    secret_type: str = Field(min_length=1, max_length=80)
    owner_type: str = Field(min_length=1, max_length=80)
    owner_id: str = Field(min_length=1, max_length=200)
    project_id: str | None = Field(default=None, max_length=200)
    allowed_purposes: list[str] = Field(default_factory=lambda: ["upstream_request"])


class VaultReplaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: SecretStr



def _actor_project_ids(user_id: str) -> set[str] | None:
    """Return project ids the actor may access, or None for unrestricted super_admin.

    Includes projects owned by the user and project_members memberships.
    """
    from grok2api.domain.rbac_repository import build_principal
    from grok2api.store.pg import connection as pg_connection
    principal = build_principal(user_id)
    if principal and principal.role == "super_admin":
        return None
    with pg_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT project_id FROM project_members WHERE user_id=%s
                   UNION
                   SELECT id FROM projects WHERE owner_user_id=%s""",
                (user_id, user_id),
            )
            return {str(r[0]) for r in cur.fetchall()}


def _assert_project_access(user_id: str, project_id: str | None) -> None:
    if project_id is None:
        # Creating global secrets requires super_admin
        allowed = _actor_project_ids(user_id)
        if allowed is not None:
            raise HTTPException(status_code=403, detail="Project is required")
        return
    allowed = _actor_project_ids(user_id)
    if allowed is None:
        return
    if project_id not in allowed:
        raise HTTPException(status_code=403, detail="Access denied")

def _require_vault_v2():
    from grok2api.features import vault_v2_enabled
    if not vault_v2_enabled():
        raise HTTPException(status_code=404, detail="Vault V2 is disabled")


@admin_router.get("/vault/secrets")
def vault_list_secrets(session: auth_module.SessionInfo = Depends(require_permission("vault.metadata.read"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        allowed = _actor_project_ids(session.user_id)
        if allowed is None:
            items = get_vault().list_meta(limit=200)
        else:
            items = get_vault().list_meta(project_ids=sorted(allowed), limit=200)
        return {
            "data": [
                {
                    "id": m.id,
                    "secret_type": m.secret_type,
                    "owner_type": m.owner_type,
                    "owner_id": m.owner_id,
                    "project_id": m.project_id,
                    "status": m.status,
                    "configured": True,
                    "mask": m.mask,
                    "revision": m.revision,
                }
                for m in items
            ]
        }
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.get("/vault/secrets/{secret_id}")
def vault_get_secret(secret_id: str, session: auth_module.SessionInfo = Depends(require_permission("vault.metadata.read"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        meta = get_vault().get_meta(f"vault://{secret_id}")
        if not meta:
            raise HTTPException(status_code=404, detail="Secret not found")
        _assert_project_access(session.user_id, meta.project_id)
        return {
            "id": meta.id,
            "secret_type": meta.secret_type,
            "owner_type": meta.owner_type,
            "owner_id": meta.owner_id,
            "project_id": meta.project_id,
            "status": meta.status,
            "configured": True,
            "mask": meta.mask,
            "revision": meta.revision,
            "allowed_purposes": meta.allowed_purposes,
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@admin_router.post("/vault/secrets", status_code=201)
def vault_store_secret(body: VaultStoreBody, request: Request, session: auth_module.SessionInfo = Depends(require_permission("vault.write"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        _assert_project_access(session.user_id, body.project_id)
        ref = get_vault().store(
            body.value.get_secret_value(),
            secret_type=body.secret_type,
            owner_type=body.owner_type,
            owner_id=body.owner_id,
            project_id=body.project_id,
            allowed_purposes=body.allowed_purposes,
            actor=session.user_id,
        )
        # Return only opaque id suffix metadata, never plaintext
        return {"ok": True, "id": ref.replace("vault://", ""), "configured": True, "mask": "********"}
    except HTTPException:
        raise
    except Exception:

        raise HTTPException(status_code=400, detail="Vault store failed")


@admin_router.post("/vault/secrets/{secret_id}/replace")
def vault_replace_secret(secret_id: str, body: VaultReplaceBody, request: Request, session: auth_module.SessionInfo = Depends(require_permission("vault.write"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        meta = get_vault().get_meta(f"vault://{secret_id}")
        if not meta:
            raise HTTPException(status_code=404, detail="Secret not found")
        _assert_project_access(session.user_id, meta.project_id)
        get_vault().replace(f"vault://{secret_id}", body.value.get_secret_value(), actor=session.user_id)
        return {"ok": True, "id": secret_id, "configured": True}
    except HTTPException:
        raise
    except Exception:

        raise HTTPException(status_code=400, detail="Vault replace failed")


@admin_router.post("/vault/secrets/{secret_id}/disable")
def vault_disable_secret(secret_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("vault.write"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        meta = get_vault().get_meta(f"vault://{secret_id}")
        if not meta:
            raise HTTPException(status_code=404, detail="Secret not found")
        _assert_project_access(session.user_id, meta.project_id)
        get_vault().disable(f"vault://{secret_id}", actor=session.user_id)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception:

        raise HTTPException(status_code=400, detail="Vault disable failed")


@admin_router.delete("/vault/secrets/{secret_id}")
def vault_destroy_secret(secret_id: str, request: Request, session: auth_module.SessionInfo = Depends(require_permission("vault.write"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        meta = get_vault().get_meta(f"vault://{secret_id}")
        if not meta:
            raise HTTPException(status_code=404, detail="Secret not found")
        _assert_project_access(session.user_id, meta.project_id)
        get_vault().destroy(f"vault://{secret_id}", actor=session.user_id)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception:

        raise HTTPException(status_code=400, detail="Vault destroy failed")




# ── Persistent Workflow (FEATURE_WORKFLOW) ───────────────────────────────────

def _clean_job(job: dict) -> dict:
    """Remove internal fields from job response."""
    return {
        "id": job.get("id"),
        "job_type": job.get("job_type"),
        "queue": job.get("queue"),
        "status": job.get("status"),
        "priority": job.get("priority"),
        "attempt": job.get("attempt"),
        "max_attempts": job.get("max_attempts"),
        "project_id": job.get("project_id"),
        "owner_user_id": job.get("owner_user_id"),
        "payload_redacted": job.get("payload_redacted"),
        "result_reference": job.get("result_reference"),
        "created_at": str(job.get("created_at") or ""),
        "updated_at": str(job.get("updated_at") or ""),
        "finished_at": str(job.get("finished_at") or ""),
        "last_error_code": job.get("last_error_code"),
    }


def _require_workflow():
    from grok2api.features import workflow_enabled
    if not workflow_enabled():
        raise HTTPException(status_code=404, detail="Not found")


def _write_audit_event(
    session: auth_module.SessionInfo,
    action: str,
    job_id: str,
    project_id: str | None,
    detail: dict | None = None,
    ip: str | None = None,
    ok: bool = True,
) -> bool:
    """Write a workflow audit event to the audit_events table.

    Returns True if the audit was written successfully, False otherwise.
    The audit write is NOT in the same transaction as the business mutation.
    Failure is logged at error level but does not roll back the mutation.
    """
    from grok2api.store.pg import connection as pg_conn
    import json as _json
    import logging
    log = logging.getLogger("grok2api.api_v2")
    try:
        with pg_conn() as conn:
            with conn.cursor() as cur:
                if detail is not None:
                    detail_json = _json.dumps(detail)
                    cur.execute(
                        """INSERT INTO audit_events
                           (actor_user_id, action, target_type, target_id, project_id, ok, detail, ip)
                           VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)""",
                        (
                            session.user_id,
                            action,
                            "workflow_job",
                            job_id,
                            project_id,
                            ok,
                            detail_json,
                            ip,
                        ),
                    )
                else:
                    cur.execute(
                        """INSERT INTO audit_events
                           (actor_user_id, action, target_type, target_id, project_id, ok, ip)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                        (
                            session.user_id,
                            action,
                            "workflow_job",
                            job_id,
                            project_id,
                            ok,
                            ip,
                        ),
                    )
                conn.commit()
        return True
    except Exception as exc:
        log.error("audit write failed for %s: %s", action, exc)
        return False


def _assert_workflow_scope(job: dict, session: auth_module.SessionInfo) -> None:
    """Assert the session user has scope access to the workflow job.

    Project job: must be project member or super_admin.
    Project-less job: must be owner or super_admin.
    Raises 404 to avoid leaking existence info.
    """
    from grok2api.domain.rbac_repository import build_principal
    principal = build_principal(session.user_id)
    is_super_admin = principal and principal.role == "super_admin"
    if is_super_admin:
        return
    project_id = job.get("project_id")
    if project_id:
        allowed = _actor_project_ids(session.user_id)
        if allowed is None:
            return
        if project_id not in allowed:
            raise HTTPException(status_code=404, detail="Job not found")
    else:
        if job.get("owner_user_id") != session.user_id:
            raise HTTPException(status_code=404, detail="Job not found")


class WorkflowEnqueueBody(BaseModel):
    job_type: str
    queue: str = "default"
    payload: dict = {}
    priority: int = 100
    idempotency_key: str | None = None
    project_id: str | None = None
    max_attempts: int = 5


@admin_router.post("/workflows/jobs", status_code=201)
def workflow_create_job(
    body: WorkflowEnqueueBody,
    request: Request,
    session: auth_module.SessionInfo = Depends(require_permission("workflows.write")),
):
    _require_workflow()
    from grok2api.workflow import enqueue_job
    from grok2api.workflow.errors import WorkflowConflict
    client_ip = _client_ip(request)
    try:
        if body.project_id:
            _assert_project_access(session.user_id, body.project_id)
        job = enqueue_job(
            job_type=body.job_type,
            queue=body.queue,
            payload=body.payload,
            priority=body.priority,
            idempotency_key=body.idempotency_key,
            owner_user_id=session.user_id,
            project_id=body.project_id,
            max_attempts=body.max_attempts,
        )
        audit_ok = _write_audit_event(
            session, "workflow.job.create", job.get("id", ""),
            body.project_id, ip=client_ip,
        )
        return {"ok": True, "job": _clean_job(job), "audit_ok": audit_ok}
    except HTTPException:
        raise
    except WorkflowConflict as exc:
        raise HTTPException(status_code=409, detail=exc.code)
    except Exception as exc:
        code = getattr(exc, "code", "enqueue_failed")
        raise HTTPException(status_code=400, detail=code)


@admin_router.get("/workflows/jobs/{job_id}")
def workflow_get_job(
    job_id: str,
    session: auth_module.SessionInfo = Depends(require_permission("workflows.read")),
):
    _require_workflow()
    from grok2api.workflow import get_job
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_workflow_scope(job, session)
    return {"ok": True, "job": _clean_job(job)}


@admin_router.post("/workflows/jobs/{job_id}/cancel")
def workflow_cancel_job(
    job_id: str,
    request: Request,
    session: auth_module.SessionInfo = Depends(require_permission("workflows.write")),
):
    _require_workflow()
    from grok2api.workflow import cancel_job, get_job
    client_ip = _client_ip(request)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_workflow_scope(job, session)
    try:
        out = cancel_job(job_id)
        audit_ok = _write_audit_event(
            session, "workflow.job.cancel", job_id,
            job.get("project_id"), ip=client_ip,
        )
        return {"ok": True, "job": _clean_job(out), "audit_ok": audit_ok}
    except HTTPException:
        raise
    except Exception as exc:
        code = getattr(exc, "code", "cancel_failed")
        raise HTTPException(status_code=400, detail=code)


@admin_router.get("/workflows/jobs")
def workflow_list_jobs(
    status: str | None = None,
    job_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    session: auth_module.SessionInfo = Depends(require_permission("workflows.read")),
):
    """List workflow jobs with DB-side scope filtering."""
    _require_workflow()
    from grok2api.workflow import list_jobs, count_jobs
    from grok2api.domain.rbac_repository import build_principal
    principal = build_principal(session.user_id)
    is_super_admin = principal and principal.role == "super_admin"

    if is_super_admin:
        jobs = list_jobs(status=status, job_type=job_type, limit=limit, offset=offset)
        total = count_jobs(status=status, job_type=job_type)
    else:
        allowed = _actor_project_ids(session.user_id)
        if allowed is not None and allowed:
            project_ids = list(allowed)
            jobs = list_jobs(
                status=status, job_type=job_type,
                project_ids=project_ids,
                owner_user_id=session.user_id,
                limit=limit, offset=offset,
            )
            total = count_jobs(
                status=status, job_type=job_type,
                project_ids=project_ids,
                owner_user_id=session.user_id,
            )
        elif allowed is not None:
            jobs = list_jobs(
                status=status, job_type=job_type,
                owner_user_id=session.user_id,
                limit=limit, offset=offset,
            )
            total = count_jobs(
                status=status, job_type=job_type,
                owner_user_id=session.user_id,
            )
        else:
            jobs = []
            total = 0

    # Clean response
    cleaned = []
    for j in jobs:
        cleaned.append({
            "id": j.get("id"),
            "job_type": j.get("job_type"),
            "queue": j.get("queue"),
            "status": j.get("status"),
            "priority": j.get("priority"),
            "attempt": j.get("attempt"),
            "max_attempts": j.get("max_attempts"),
            "project_id": j.get("project_id"),
            "owner_user_id": j.get("owner_user_id"),
            "created_at": str(j.get("created_at") or ""),
            "updated_at": str(j.get("updated_at") or ""),
            "finished_at": str(j.get("finished_at") or ""),
            "last_error_code": j.get("last_error_code"),
        })
    return {"ok": True, "data": cleaned, "total": total}


@admin_router.get("/workflows/jobs/{job_id}/events")
def workflow_get_events(
    job_id: str,
    session: auth_module.SessionInfo = Depends(require_permission("workflows.read")),
):
    """Get events for a workflow job."""
    _require_workflow()
    from grok2api.workflow import get_job
    from grok2api.workflow.repository import list_events
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_workflow_scope(job, session)
    events = list_events(job_id, limit=200)
    return {"ok": True, "data": events}


@admin_router.post("/workflows/jobs/{job_id}/retry")
def workflow_retry_job(
    job_id: str,
    request: Request,
    session: auth_module.SessionInfo = Depends(require_permission("workflows.write")),
):
    """Retry a terminal/dead_letter workflow job."""
    _require_workflow()
    from grok2api.workflow import retry_job, get_job
    client_ip = _client_ip(request)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_workflow_scope(job, session)
    if job.get("status") not in ("dead_letter", "failed", "cancelled"):
        raise HTTPException(status_code=400, detail="Only dead_letter, failed, or cancelled jobs can be retried")
    try:
        out = retry_job(job_id)
        if not out:
            raise HTTPException(status_code=409, detail="Job cannot be retried")
        audit_ok = _write_audit_event(
            session, "workflow.job.retry", job_id,
            job.get("project_id"), ip=client_ip,
        )
        return {"ok": True, "job": {
            "id": out.get("id"),
            "status": out.get("status"),
            "job_type": out.get("job_type"),
        }, "audit_ok": audit_ok}
    except HTTPException:
        raise
    except Exception as exc:
        code = getattr(exc, "code", "retry_failed")
        raise HTTPException(status_code=400, detail=code)


@admin_router.get("/vault/keys")
def vault_list_keys(session: auth_module.SessionInfo = Depends(require_permission("vault.rotate"))):
    _require_vault_v2()
    from grok2api.security.vault_v2 import get_vault
    try:
        return {"data": get_vault().list_keys()}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")
