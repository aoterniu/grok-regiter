"""PostgreSQL repository for OpenAI accounts and model capabilities."""
from __future__ import annotations

import json
import uuid
from typing import Any

from grok2api.providers.base import ModelSpec
from grok2api.security.redaction import redact
from grok2api.security.vault import SecretEnvelope, reveal, seal
from grok2api.features import vault_v2_enabled
from grok2api.store.pg import _ts, _unix, connection, json_dump, pg_enabled

PROVIDER = "openai"


def _vault_store_token(value: str, *, account_id: str, which: str, cur=None) -> str:
    from grok2api.security.vault_v2 import get_vault
    vault = get_vault()
    return vault.store(
        value,
        secret_type=f"openai_{which}_token",
        owner_type="provider_account",
        owner_id=account_id,
        project_id=None,
        allowed_purposes=["upstream_request", "token_refresh"],
        actor="openai_repository",
        cur=cur,
    )


def reveal_token(ref: str | None, *, purpose: str, account_id: str, service: str = "openai_runtime"):
    """Context manager for short-lived token reveal with owner binding."""
    from contextlib import contextmanager, nullcontext
    if not ref:
        @contextmanager
        def _empty():
            yield None
        return _empty()
    from grok2api.security.vault_v2 import get_vault
    vault = get_vault()
    return vault.reveal(
        ref,
        purpose=purpose,
        project_id=None,
        actor="openai_repository",
        service=service,
        expected_owner_type="provider_account",
        expected_owner_id=account_id,
    )




def _require_store() -> None:
    if not pg_enabled():
        raise RuntimeError("PostgreSQL is required for OpenAI provider accounts")


def _json(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return fallback
    return value if isinstance(value, type(fallback)) else fallback


def save_account(data: dict[str, Any]) -> dict[str, Any]:
    """Persist an OAuth/session import without returning its secret fields."""
    _require_store()
    if not isinstance(data, dict):
        raise ValueError("account must be an object")
    access = str(data.get("access_token") or data.get("token") or "").strip()
    refresh = str(data.get("refresh_token") or "").strip()
    if not access and not refresh:
        raise ValueError("access_token or refresh_token is required")
    account_id = str(data.get("id") or uuid.uuid4().hex)
    email = str(data.get("email") or "").strip().lower() or None
    if not email:
        raise ValueError("email is required")
    use_v2 = vault_v2_enabled()
    access_env: SecretEnvelope | None = None
    refresh_env: SecretEnvelope | None = None
    access_ref = None
    refresh_ref = None
    if use_v2:
        # refs created after account_id is finalized
        pass
    else:
        access_env = seal(access) if access else None
        refresh_env = seal(refresh) if refresh else None
    expires_at = _ts(data.get("expires_at"))
    tags = data.get("tags") if isinstance(data.get("tags"), list) else []
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    with connection() as conn:
        with conn.cursor() as cur:
            # A repeated import for the same email updates the existing account,
            # preserving the stable pool id and all runtime health counters.
            cur.execute("SELECT id FROM provider_accounts WHERE provider=%s AND email=%s", (PROVIDER, email))
            row = cur.fetchone()
            if row:
                account_id = str(row[0])
            cur.execute(
                """INSERT INTO provider_accounts
                   (id, provider, account_type, email, account_id, plan_type, status, enabled,
                    group_id, proxy_binding, tags, quota_snapshot, metadata, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'active',%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,now())
                   ON CONFLICT (id) DO UPDATE SET
                     account_type=EXCLUDED.account_type, email=EXCLUDED.email,
                     account_id=EXCLUDED.account_id, plan_type=EXCLUDED.plan_type,
                     enabled=EXCLUDED.enabled, group_id=EXCLUDED.group_id,
                     proxy_binding=EXCLUDED.proxy_binding, tags=EXCLUDED.tags,
                     quota_snapshot=EXCLUDED.quota_snapshot, metadata=EXCLUDED.metadata,
                     status=CASE WHEN provider_accounts.status='login_required' THEN 'active' ELSE provider_accounts.status END,
                     updated_at=now()""",
                (account_id, PROVIDER, str(data.get("account_type") or "oauth"), email,
                 data.get("account_id"), data.get("plan_type"), bool(data.get("enabled", True)),
                 data.get("group_id"), data.get("proxy_binding"), json_dump(tags),
                 json_dump(data.get("quota_snapshot") if isinstance(data.get("quota_snapshot"), dict) else {}), json_dump(metadata)),
            )
            if use_v2:
                cur.execute(
                    "SELECT access_secret_ref, refresh_secret_ref FROM provider_account_tokens WHERE account_id=%s FOR UPDATE",
                    (account_id,),
                )
                prev = cur.fetchone() or (None, None)
                if access:
                    access_ref = _vault_store_token(access, account_id=account_id, which="access", cur=cur)
                if refresh:
                    refresh_ref = _vault_store_token(refresh, account_id=account_id, which="refresh", cur=cur)
                cur.execute(
                    """INSERT INTO provider_account_tokens
                       (account_id, access_ciphertext, refresh_ciphertext, expires_at, key_id, key_version, token_version,
                        access_secret_ref, refresh_secret_ref, updated_at)
                       VALUES (%s,NULL,NULL,%s,'vault-v2',1,1,%s,%s,now())
                       ON CONFLICT (account_id) DO UPDATE SET
                         expires_at=COALESCE(EXCLUDED.expires_at, provider_account_tokens.expires_at),
                         access_secret_ref=COALESCE(EXCLUDED.access_secret_ref, provider_account_tokens.access_secret_ref),
                         refresh_secret_ref=COALESCE(EXCLUDED.refresh_secret_ref, provider_account_tokens.refresh_secret_ref),
                         key_id='vault-v2',
                         token_version=provider_account_tokens.token_version+1, updated_at=now()""",
                    (account_id, expires_at, access_ref, refresh_ref),
                )
                # Destroy only the token sides that were actually replaced in this write.
                # Access-only updates must retain the live refresh ref (and vice versa).
                from grok2api.security.vault_v2 import get_vault
                vault = get_vault()
                old_access_ref, old_refresh_ref = prev[0], prev[1]
                if access and old_access_ref and old_access_ref != access_ref:
                    vault.destroy(old_access_ref, actor="openai_repository", cur=cur)
                if refresh and old_refresh_ref and old_refresh_ref != refresh_ref:
                    vault.destroy(old_refresh_ref, actor="openai_repository", cur=cur)
            else:
                cur.execute(
                    """INSERT INTO provider_account_tokens
                       (account_id, access_ciphertext, refresh_ciphertext, expires_at, key_id, key_version, token_version, updated_at)
                       VALUES (%s,%s,%s,%s,%s,1,1,now())
                       ON CONFLICT (account_id) DO UPDATE SET
                         access_ciphertext=COALESCE(EXCLUDED.access_ciphertext, provider_account_tokens.access_ciphertext),
                         refresh_ciphertext=COALESCE(EXCLUDED.refresh_ciphertext, provider_account_tokens.refresh_ciphertext),
                         expires_at=COALESCE(EXCLUDED.expires_at, provider_account_tokens.expires_at),
                         key_id=EXCLUDED.key_id,
                         token_version=provider_account_tokens.token_version+1, updated_at=now()""",
                    (account_id, access_env.ciphertext if access_env else None,
                     refresh_env.ciphertext if refresh_env else None, expires_at,
                     (access_env or refresh_env).key_id if (access_env or refresh_env) else "legacy"),
                )
        conn.commit()
    return get_account(account_id) or {"id": account_id, "provider": PROVIDER, "email": email}


def get_account(account_id: str, *, include_tokens: bool = False) -> dict[str, Any] | None:
    _require_store()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT a.id,a.provider,a.account_type,a.email,a.account_id,a.plan_type,a.status,a.enabled,
                          a.group_id,a.proxy_binding,a.tags,a.quota_snapshot,a.usage_count,a.last_refresh_at,
                          a.last_probe_at,a.last_error,a.cooldown_until,a.metadata,a.created_at,a.updated_at,
                          t.access_ciphertext,t.refresh_ciphertext,t.expires_at,t.token_version,
                          t.access_secret_ref,t.refresh_secret_ref
                   FROM provider_accounts a LEFT JOIN provider_account_tokens t ON t.account_id=a.id
                   WHERE a.id=%s AND a.provider=%s""", (account_id, PROVIDER))
            row = cur.fetchone()
    if not row:
        return None
    keys = ("id","provider","account_type","email","account_id","plan_type","status","enabled","group_id","proxy_binding","tags","quota_snapshot","usage_count","last_refresh_at","last_probe_at","last_error","cooldown_until","metadata","created_at","updated_at","_access","_refresh","expires_at","token_version","_access_ref","_refresh_ref")
    out = dict(zip(keys, row))
    out["tags"] = _json(out["tags"], [])
    out["quota_snapshot"] = _json(out["quota_snapshot"], {})
    out["metadata"] = _json(out["metadata"], {})
    for k in ("last_refresh_at", "last_probe_at", "cooldown_until", "created_at", "updated_at", "expires_at"):
        out[k] = _unix(out[k])
    if include_tokens:
        # Mixed-row safe: each token side independently uses V2 ref or legacy ciphertext.
        access_ref = out.pop("_access_ref", None)
        refresh_ref = out.pop("_refresh_ref", None)
        access_ct = out.pop("_access", None)
        refresh_ct = out.pop("_refresh", None)
        if access_ref:
            out["access_secret_ref"] = access_ref
        else:
            out["access_token"] = reveal(access_ct)
        if refresh_ref:
            out["refresh_secret_ref"] = refresh_ref
        else:
            out["refresh_token"] = reveal(refresh_ct)
        return out
    out.pop("_access", None); out.pop("_refresh", None)
    out.pop("_access_ref", None); out.pop("_refresh_ref", None)
    out["has_access_token"] = True  # token existence is intentionally not exposed precisely
    out["has_refresh_token"] = bool(row[21] or (len(row) > 25 and row[25]))
    return redact(out)


def list_accounts() -> list[dict[str, Any]]:
    _require_store()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM provider_accounts WHERE provider=%s ORDER BY updated_at DESC", (PROVIDER,))
            ids = [str(r[0]) for r in cur.fetchall()]
    return [a for aid in ids if (a := get_account(aid))]


def select_account(*, model: str | None = None) -> dict[str, Any] | None:
    """Atomically choose a healthy least-used account and increment its counter."""
    _require_store()
    with connection() as conn:
        with conn.cursor() as cur:
            # Older expansion builds persisted transient errors as status=cooldown.
            # Recover such rows atomically before choosing an account. New writes
            # keep status=active and use cooldown_until as the sole temporary gate.
            cur.execute(
                """UPDATE provider_accounts SET status='active', updated_at=now()
                   WHERE provider=%s AND status='cooldown'
                     AND cooldown_until IS NOT NULL AND cooldown_until <= now()""",
                (PROVIDER,),
            )
            cur.execute(
                """SELECT id FROM provider_accounts
                   WHERE provider=%s AND enabled=true AND status='active'
                     AND (cooldown_until IS NULL OR cooldown_until <= now())
                   ORDER BY usage_count ASC, updated_at ASC FOR UPDATE SKIP LOCKED LIMIT 1""", (PROVIDER,))
            row = cur.fetchone()
            if not row:
                return None
            account_id = str(row[0])
            cur.execute("UPDATE provider_accounts SET usage_count=usage_count+1, updated_at=now() WHERE id=%s", (account_id,))
        conn.commit()
    return get_account(account_id, include_tokens=True)


def update_tokens(account_id: str, *, access_token: str, refresh_token: str | None, expires_at: Any, expected_version: int | None = None) -> bool:
    _require_store()
    use_v2 = vault_v2_enabled()
    with connection() as conn:
        with conn.cursor() as cur:
            if use_v2:
                cur.execute(
                    "SELECT access_secret_ref, refresh_secret_ref FROM provider_account_tokens WHERE account_id=%s FOR UPDATE",
                    (account_id,),
                )
                prev = cur.fetchone() or (None, None)
                access_ref = _vault_store_token(access_token, account_id=account_id, which="access", cur=cur)
                refresh_ref = (
                    _vault_store_token(refresh_token, account_id=account_id, which="refresh", cur=cur)
                    if refresh_token else None
                )
                sql = """UPDATE provider_account_tokens SET access_secret_ref=%s,
                       refresh_secret_ref=COALESCE(%s,refresh_secret_ref), expires_at=%s,
                       key_id='vault-v2', token_version=token_version+1, updated_at=now()
                       WHERE account_id=%s"""
                params: list[Any] = [access_ref, refresh_ref, _ts(expires_at), account_id]
            else:
                access = seal(access_token)
                refresh = seal(refresh_token) if refresh_token else None
                sql = """UPDATE provider_account_tokens SET access_ciphertext=%s,
                       refresh_ciphertext=COALESCE(%s,refresh_ciphertext), expires_at=%s,
                       key_id=%s,token_version=token_version+1,updated_at=now() WHERE account_id=%s"""
                params = [access.ciphertext, refresh.ciphertext if refresh else None, _ts(expires_at), access.key_id, account_id]
            if expected_version is not None:
                sql += " AND token_version=%s"
                params.append(int(expected_version))
            cur.execute(sql, params)
            updated = cur.rowcount > 0
            if not updated:
                conn.rollback()
                return False
            if use_v2:
                # Destroy only replaced sides after CAS win; failure rolls back entire update.
                from grok2api.security.vault_v2 import get_vault
                vault = get_vault()
                old_access_ref, old_refresh_ref = prev[0], prev[1]
                if old_access_ref and old_access_ref != access_ref:
                    vault.destroy(old_access_ref, actor="openai_repository", cur=cur)
                if refresh_token and old_refresh_ref and old_refresh_ref != refresh_ref:
                    vault.destroy(old_refresh_ref, actor="openai_repository", cur=cur)
            cur.execute("UPDATE provider_accounts SET status='active',last_refresh_at=now(),last_error=NULL,updated_at=now() WHERE id=%s", (account_id,))
        conn.commit()
    return True


def mark_failure(account_id: str, *, status_code: int | None, message: str) -> None:
    _require_store()
    permanent = status_code in (401, 403)
    with connection() as conn:
        with conn.cursor() as cur:
            # 429/5xx/network failures are transient. Do not change status to a
            # non-selectable value, otherwise a finite cooldown becomes permanent.
            cur.execute(
                """UPDATE provider_accounts
                   SET status=CASE WHEN %s THEN 'login_required' ELSE 'active' END,
                       last_error=%s,
                       cooldown_until=CASE WHEN %s THEN cooldown_until ELSE now()+interval '30 seconds' END,
                       updated_at=now()
                   WHERE id=%s AND provider=%s""",
                (permanent, str(message)[:300], permanent, account_id, PROVIDER),
            )
        conn.commit()


def list_models() -> list[ModelSpec]:
    if not pg_enabled():
        return []
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,upstream_id,display_name,capabilities,priority,enabled,metadata FROM provider_model_specs WHERE provider=%s ORDER BY priority,id", (PROVIDER,))
            rows = cur.fetchall()
    return [ModelSpec(id=str(r[0]), provider=PROVIDER, upstream_id=str(r[1]), display_name=r[2], capabilities=frozenset(_json(r[3], ["chat"])), priority=int(r[4]), enabled=bool(r[5]), metadata=_json(r[6], {})) for r in rows]


def upsert_model(spec: ModelSpec) -> None:
    _require_store()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO provider_model_specs (provider,id,upstream_id,display_name,capabilities,priority,enabled,metadata,updated_at)
                         VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb,now())
                         ON CONFLICT (provider,id) DO UPDATE SET upstream_id=EXCLUDED.upstream_id,display_name=EXCLUDED.display_name,capabilities=EXCLUDED.capabilities,priority=EXCLUDED.priority,enabled=EXCLUDED.enabled,metadata=EXCLUDED.metadata,updated_at=now()""", (PROVIDER,spec.id,spec.upstream_id,spec.display_name,json_dump(sorted(spec.capabilities)),spec.priority,spec.enabled,json_dump(spec.metadata)))
        conn.commit()
