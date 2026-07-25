"""Official Microsoft Graph/Entra bulk provisioning job store.

This deliberately does not automate Outlook.com consumer registration or copy
browser automation from third-party projects (e.g. LainsNL/OutlookRegister,
lzc-shake/create-outlook-mail; treat SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto
as stub-only negative reference). Those consumer tools are external
reference routes only; see docs/chatgpt-multimodal-expansion-requirements.md
§10.15. Workers use this durable plan to create only organization accounts an
authorized tenant administrator controls.
"""
from __future__ import annotations
import re
import uuid
from typing import Any
from grok2api.store.pg import connection, json_dump, pg_enabled

_SAFE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$", re.I)

def preview(*, domain: str, prefix: str, start_index: int, count: int) -> list[dict[str, str]]:
    domain = domain.strip().lower()
    prefix = prefix.strip().lower()
    if not _SAFE.fullmatch(prefix) or "." not in domain or count < 1 or count > 1000:
        raise ValueError("invalid prefix, verified domain, or count")
    return [{"upn": f"{prefix}{i}@{domain}", "display_name": f"{prefix}{i}"} for i in range(start_index, start_index + count)]

def create_job(*, tenant_id: str, domain: str, pool_id: str, request_key: str, items: list[dict[str, str]], profile: dict[str, Any]) -> dict[str, Any]:
    if not pg_enabled(): raise RuntimeError("PostgreSQL is required for provisioning jobs")
    if not tenant_id or not pool_id or not request_key: raise ValueError("tenant_id, pool_id and request_key are required")
    job_id = uuid.uuid4().hex
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,status FROM outlook_provisioning_jobs WHERE tenant_id=%s AND verified_domain=%s AND request_key=%s", (tenant_id, domain, request_key))
            existing = cur.fetchone()
            if existing:
                return {"id": str(existing[0]), "status": existing[1], "idempotent": True}
            cur.execute("INSERT INTO outlook_provisioning_jobs (id,tenant_id,verified_domain,pool_id,request_key,profile) VALUES (%s,%s,%s,%s,%s,%s::jsonb)", (job_id,tenant_id,domain,pool_id,request_key,json_dump(profile)))
            for item in items:
                upn = item["upn"]
                cur.execute("INSERT INTO outlook_provisioning_items (id,job_id,upn,display_name,idempotency_key) VALUES (%s,%s,%s,%s,%s)", (uuid.uuid4().hex,job_id,upn,item.get("display_name"),f"{tenant_id}:{upn}"))
        conn.commit()
    return {"id": job_id, "status": "queued", "count": len(items), "idempotent": False}

def get_job(job_id: str) -> dict[str, Any] | None:
    if not pg_enabled(): return None
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,tenant_id,verified_domain,pool_id,status,cancel_requested,created_at,updated_at FROM outlook_provisioning_jobs WHERE id=%s", (job_id,))
            job = cur.fetchone()
            if not job: return None
            cur.execute("SELECT status,count(*) FROM outlook_provisioning_items WHERE job_id=%s GROUP BY status", (job_id,))
            counts = {str(s): int(n) for s,n in cur.fetchall()}
    return {"id":job[0],"tenant_id":job[1],"verified_domain":job[2],"pool_id":job[3],"status":job[4],"cancel_requested":bool(job[5]),"counts":counts}

def set_job_status(job_id: str, status: str) -> bool:
    if status not in {"queued","paused","cancelled"}: raise ValueError("invalid job status")
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE outlook_provisioning_jobs SET status=%s,cancel_requested=%s,updated_at=now() WHERE id=%s", (status,status=="cancelled",job_id)); ok=cur.rowcount>0
        conn.commit()
    return ok
