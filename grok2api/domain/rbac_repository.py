"""Database-authoritative RBAC reads; callers deny on every store failure."""
from __future__ import annotations
from typing import Any
from grok2api.domain.rbac import Principal, allows
from grok2api.store.pg import connection, json_dump, pg_enabled
from grok2api.security.redaction import redact

def build_principal(user_id: str, project_id: str | None = None) -> Principal | None:
    if not pg_enabled() or not user_id: return None
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id,username,role,status,must_change_password FROM users WHERE id=%s", (user_id,)); row=cur.fetchone()
                if not row or row[3] != 'active': return None
                project_role = None
                effective_role = row[2]
                if project_id:
                    cur.execute("SELECT role FROM project_members WHERE project_id=%s AND user_id=%s", (project_id,user_id)); hit=cur.fetchone()
                    if not hit: return None
                    project_role=hit[0]; effective_role=project_role
                cur.execute("SELECT p.name FROM roles r JOIN role_permissions rp ON rp.role_id=r.id JOIN permissions p ON p.id=rp.permission_id WHERE r.name=%s", (effective_role,))
                permissions=frozenset(str(item[0]) for item in cur.fetchall())
                cur.execute("SELECT 1 FROM roles WHERE name=%s", (effective_role,))
                if not cur.fetchone(): return None
        return Principal(user_id=row[0], role=effective_role, must_change_password=bool(row[4]), username=row[1], status=row[3], project_id=project_id, project_role=project_role, permissions=permissions)
    except Exception: return None

def check(user_id: str, permission: str, project_id: str | None = None) -> bool:
    principal=build_principal(user_id,project_id)
    return allows(principal,permission)

def audit(actor_user_id: str | None, action: str, *, target_type: str | None=None, target_id: str | None=None, project_id: str | None=None, ok: bool=True, detail: dict[str,Any]|None=None, ip: str | None=None, user_agent: str | None=None) -> None:
    try:
        if not isinstance(action, str) or not action.strip():
            raise ValueError("invalid action")
        if not pg_enabled():
            raise RuntimeError("store unavailable")
        payload = json_dump(redact(detail or {}))
        safe_ip = str(ip or "")[:80] or None
        safe_ua = str(user_agent or "")[:300] or None
        with connection() as conn:
            with conn.cursor() as cur: cur.execute("INSERT INTO audit_events(actor_user_id,action,target_type,target_id,project_id,ok,detail,ip,user_agent) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)",(actor_user_id,str(action)[:120],target_type,target_id,project_id,ok,payload,safe_ip,safe_ua))
            conn.commit()
    except Exception:
        # Do not chain database/serialization exceptions: they may include values.
        raise RuntimeError("audit write failed") from None
