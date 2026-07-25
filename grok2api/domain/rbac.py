"""Fail-closed RBAC primitives; legacy admin paths remain unchanged while flag off."""
from __future__ import annotations
from dataclasses import dataclass
from grok2api.features import enabled

ROLES = frozenset({"super_admin", "admin", "operator", "viewer"})
ROLE_PERMISSIONS = {
    "super_admin": {"*"}, "admin": {"accounts.read", "accounts.write", "workflows.read"},
    "operator": {"accounts.read", "workflows.read"}, "viewer": {"accounts.read"},
}
@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str
    must_change_password: bool = False
    username: str | None = None
    status: str = "active"
    project_id: str | None = None
    project_role: str | None = None
    permissions: frozenset[str] | None = None

def multi_tenant_enabled() -> bool:
    return enabled("FEATURE_MULTI_TENANT")

def allows(principal: Principal | None, permission: str) -> bool:
    if principal is None or principal.status != "active" or principal.role not in ROLES or not permission: return False
    if principal.must_change_password and permission not in {"auth.session", "auth.change_password", "auth.logout"}: return False
    # An empty database result is an explicit deny, never a static fallback.
    if principal.permissions is None:
        if multi_tenant_enabled():
            return False
        perms = ROLE_PERMISSIONS.get(principal.role, set())
    else:
        perms = principal.permissions
    return "*" in perms or permission in perms
