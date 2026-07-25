"""PostgreSQL connection pool + schema bootstrap (optional Phase 2 backend).

Requires: pip install 'psycopg[binary,pool]>=3.1'
Configured via DATABASE_URL / GROK2API_DATABASE_URL.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from grok2api.config import DATABASE_URL

_pool = None
_pool_lock = threading.Lock()
_schema_ready = False
_import_error: str | None = None

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY,
  email TEXT,
  user_id TEXT,
  team_id TEXT,
  payload JSONB NOT NULL,
  expires_at TIMESTAMPTZ,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_accounts_email ON accounts (email);
CREATE INDEX IF NOT EXISTS idx_accounts_user_id ON accounts (user_id);

CREATE TABLE IF NOT EXISTS api_keys (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  prefix TEXT NOT NULL,
  key_hash TEXT NOT NULL UNIQUE,
  secret TEXT,
  enabled BOOLEAN NOT NULL DEFAULT true,
  note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at TIMESTAMPTZ,
  request_count BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS app_settings (
  key TEXT PRIMARY KEY,
  value JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS account_pool (
  account_id TEXT PRIMARY KEY,
  enabled BOOLEAN NOT NULL DEFAULT true,
  weight INT NOT NULL DEFAULT 1,
  disabled_for_quota BOOLEAN NOT NULL DEFAULT false,
  disabled_reason TEXT,
  quota_disabled_at TIMESTAMPTZ,
  quota_source TEXT,
  last_quota JSONB,
  last_probe JSONB,
  blocked_models JSONB NOT NULL DEFAULT '{}'::jsonb,
  request_count BIGINT NOT NULL DEFAULT 0,
  success_count BIGINT NOT NULL DEFAULT 0,
  fail_count BIGINT NOT NULL DEFAULT 0,
  last_used_at TIMESTAMPTZ,
  last_error TEXT,
  cooldown_until TIMESTAMPTZ,
  -- Extra durable meta (probe streaks, disabled_source, consecutive_fails, …)
  extra JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Columns / tables added after initial deploy — applied idempotently on connect.
_SCHEMA_MIGRATIONS = (
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS extra JSONB NOT NULL DEFAULT '{}'::jsonb",
    # Durable account status fields (bound to account_id; not recomputed from Redis).
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS pool_status TEXT NOT NULL DEFAULT 'normal'",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS cooldown_count INT NOT NULL DEFAULT 0",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS cooldown_reason TEXT",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS cooldown_code TEXT",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS cooldown_model TEXT",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS cooldown_tokens_actual BIGINT",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS cooldown_tokens_limit BIGINT",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS last_probe_status TEXT",
    "CREATE INDEX IF NOT EXISTS idx_account_pool_status ON account_pool (pool_status)",
    "CREATE INDEX IF NOT EXISTS idx_account_pool_cooldown_count ON account_pool (cooldown_count) WHERE cooldown_count > 0",
    """
    CREATE TABLE IF NOT EXISTS admin_audit_logs (
      id BIGSERIAL PRIMARY KEY,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      actor TEXT,
      action TEXT NOT NULL,
      target_type TEXT,
      target_id TEXT,
      summary TEXT,
      detail JSONB NOT NULL DEFAULT '{}'::jsonb,
      ip TEXT,
      user_agent TEXT,
      ok BOOLEAN NOT NULL DEFAULT true
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_audit_logs_created_at ON admin_audit_logs (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_admin_audit_logs_action ON admin_audit_logs (action)",
    "CREATE INDEX IF NOT EXISTS idx_admin_audit_logs_target ON admin_audit_logs (target_type, target_id)",
    # Background / long-running task log (registration, SSO import, probe, renew…).
    """
    CREATE TABLE IF NOT EXISTS task_logs (
      id BIGSERIAL PRIMARY KEY,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      finished_at TIMESTAMPTZ,
      kind TEXT NOT NULL,
      task_id TEXT,
      status TEXT NOT NULL DEFAULT 'running',
      summary TEXT,
      detail JSONB NOT NULL DEFAULT '{}'::jsonb,
      ok BOOLEAN,
      progress_done INTEGER NOT NULL DEFAULT 0,
      progress_total INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_logs_created_at ON task_logs (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_kind ON task_logs (kind)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_status ON task_logs (status)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_task_id ON task_logs (task_id)",
    # Token / request usage daily rollups (proxy-side analytics).
    """
    CREATE TABLE IF NOT EXISTS usage_daily (
      day DATE NOT NULL,
      dim TEXT NOT NULL,
      dim_id TEXT NOT NULL DEFAULT '',
      requests BIGINT NOT NULL DEFAULT 0,
      success BIGINT NOT NULL DEFAULT 0,
      fail BIGINT NOT NULL DEFAULT 0,
      prompt_tokens BIGINT NOT NULL DEFAULT 0,
      completion_tokens BIGINT NOT NULL DEFAULT 0,
      total_tokens BIGINT NOT NULL DEFAULT 0,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      PRIMARY KEY (day, dim, dim_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_usage_daily_dim_day ON usage_daily (dim, day DESC)",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS prompt_tokens_total BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS completion_tokens_total BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS total_tokens_total BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS prompt_tokens_total BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS completion_tokens_total BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE account_pool ADD COLUMN IF NOT EXISTS total_tokens_total BIGINT NOT NULL DEFAULT 0",
    # Per-request usage detail (token breakdown, caller API key, client IP, cache).
    """
    CREATE TABLE IF NOT EXISTS usage_events (
      id BIGSERIAL PRIMARY KEY,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      api_key_id TEXT,
      account_id TEXT,
      model TEXT,
      protocol TEXT,
      path TEXT,
      stream BOOLEAN,
      ok BOOLEAN NOT NULL DEFAULT true,
      prompt_tokens BIGINT NOT NULL DEFAULT 0,
      completion_tokens BIGINT NOT NULL DEFAULT 0,
      total_tokens BIGINT NOT NULL DEFAULT 0,
      cache_read_tokens BIGINT NOT NULL DEFAULT 0,
      cache_creation_tokens BIGINT NOT NULL DEFAULT 0,
      reasoning_tokens BIGINT NOT NULL DEFAULT 0,
      client_ip TEXT,
      user_agent TEXT,
      status_code INT,
      latency_ms INT,
      ttft_ms INT,
      error TEXT,
      detail JSONB NOT NULL DEFAULT '{}'::jsonb
    )
    """,
    # Existing DBs created before ttft_ms: add column idempotently.
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS ttft_ms INT",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_created_at ON usage_events (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_api_key ON usage_events (api_key_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_account ON usage_events (account_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_model ON usage_events (model, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_protocol ON usage_events (protocol, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_client_ip ON usage_events (client_ip, created_at DESC)",
    # Upstream model catalog (synced from cli-chat-proxy /v1/models).
    """
    CREATE TABLE IF NOT EXISTS models (
      id TEXT PRIMARY KEY,
      name TEXT,
      description TEXT,
      owned_by TEXT NOT NULL DEFAULT 'xai',
      hidden BOOLEAN NOT NULL DEFAULT false,
      synthetic BOOLEAN NOT NULL DEFAULT false,
      context_window BIGINT,
      supports_reasoning_effort BOOLEAN,
      extra JSONB NOT NULL DEFAULT '{}'::jsonb,
      sort_order INT NOT NULL DEFAULT 100,
      fetched_at TIMESTAMPTZ,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_models_hidden ON models (hidden)",
    "CREATE INDEX IF NOT EXISTS idx_models_sort ON models (sort_order, id)",
    # Unified providers.  These tables are additive: legacy Grok accounts remain
    # in accounts/account_pool and are consumed through an adapter.
    """
    CREATE TABLE IF NOT EXISTS provider_accounts (
      id TEXT PRIMARY KEY,
      provider TEXT NOT NULL,
      account_type TEXT NOT NULL DEFAULT 'oauth',
      email TEXT,
      account_id TEXT,
      plan_type TEXT,
      status TEXT NOT NULL DEFAULT 'active',
      enabled BOOLEAN NOT NULL DEFAULT true,
      group_id TEXT,
      proxy_binding TEXT,
      tags JSONB NOT NULL DEFAULT '[]'::jsonb,
      quota_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
      usage_count BIGINT NOT NULL DEFAULT 0,
      last_refresh_at TIMESTAMPTZ,
      last_probe_at TIMESTAMPTZ,
      last_error TEXT,
      cooldown_until TIMESTAMPTZ,
      metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_provider_accounts_select ON provider_accounts (provider, enabled, status, cooldown_until, usage_count)",
    # Repair early expansion deployments that wrote transient failures as a
    # non-selectable `cooldown` status. Runtime cooldown is represented by
    # cooldown_until while status stays active.
    "UPDATE provider_accounts SET status = 'active' WHERE status = 'cooldown'",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_provider_accounts_provider_email ON provider_accounts (provider, email) WHERE email IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS provider_account_tokens (
      account_id TEXT PRIMARY KEY REFERENCES provider_accounts(id) ON DELETE CASCADE,
      access_ciphertext TEXT,
      refresh_ciphertext TEXT,
      expires_at TIMESTAMPTZ,
      key_id TEXT NOT NULL,
      key_version INT NOT NULL DEFAULT 1,
      token_version BIGINT NOT NULL DEFAULT 0,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "ALTER TABLE provider_account_tokens ADD COLUMN IF NOT EXISTS token_version BIGINT NOT NULL DEFAULT 0",
    """
    DO $$
    DECLARE existing_fk TEXT;
    BEGIN
      SELECT conname INTO existing_fk
        FROM pg_constraint
       WHERE conrelid='provider_account_tokens'::regclass
         AND confrelid='provider_accounts'::regclass
         AND contype='f'
       LIMIT 1;
      IF existing_fk IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname=existing_fk AND conrelid='provider_account_tokens'::regclass
           AND confdeltype='c'
      ) THEN
        EXECUTE format('ALTER TABLE provider_account_tokens DROP CONSTRAINT %I', existing_fk);
        existing_fk := NULL;
      END IF;
      IF existing_fk IS NULL THEN
        ALTER TABLE provider_account_tokens
          ADD CONSTRAINT provider_account_tokens_account_id_fkey
          FOREIGN KEY (account_id) REFERENCES provider_accounts(id) ON DELETE CASCADE;
      END IF;
    END $$
    """,
    """
    CREATE TABLE IF NOT EXISTS provider_model_specs (
      provider TEXT NOT NULL,
      id TEXT NOT NULL,
      upstream_id TEXT NOT NULL,
      display_name TEXT,
      capabilities JSONB NOT NULL DEFAULT '[\"chat\"]'::jsonb,
      priority INT NOT NULL DEFAULT 100,
      enabled BOOLEAN NOT NULL DEFAULT true,
      metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      PRIMARY KEY (provider, id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_provider_model_specs_public ON provider_model_specs (id, enabled, priority)",
    """
    CREATE TABLE IF NOT EXISTS media_tasks (
      id TEXT PRIMARY KEY,
      provider TEXT NOT NULL,
      account_id TEXT,
      kind TEXT NOT NULL,
      model TEXT,
      status TEXT NOT NULL,
      idempotency_key TEXT,
      upstream_task_id TEXT,
      request_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
      result JSONB NOT NULL DEFAULT '{}'::jsonb,
      error_code TEXT,
      error_redacted TEXT,
      cancel_requested BOOLEAN NOT NULL DEFAULT false,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      finished_at TIMESTAMPTZ
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_media_tasks_idempotency ON media_tasks (idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_media_tasks_status ON media_tasks (status, updated_at)",
    # Official Microsoft 365 / Entra provisioning. Secret material is held by
    # credential references, never by provisioning job payloads.
    """
    CREATE TABLE IF NOT EXISTS outlook_provisioning_jobs (
      id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, verified_domain TEXT NOT NULL,
      pool_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', request_key TEXT NOT NULL,
      profile JSONB NOT NULL DEFAULT '{}'::jsonb, cancel_requested BOOLEAN NOT NULL DEFAULT false,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (tenant_id, verified_domain, request_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS outlook_provisioning_items (
      id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES outlook_provisioning_jobs(id) ON DELETE CASCADE,
      upn TEXT NOT NULL, display_name TEXT, status TEXT NOT NULL DEFAULT 'queued',
      graph_object_id TEXT, idempotency_key TEXT NOT NULL, mail_credential_ref TEXT,
      mailbox_id TEXT, error_redacted TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(job_id, upn), UNIQUE(idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_outlook_provisioning_items_claim ON outlook_provisioning_items (status, updated_at)",
    # Phase 1 identity/RBAC foundation; additive and disabled until FEATURE_MULTI_TENANT.
    "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'viewer', must_change_password BOOLEAN NOT NULL DEFAULT false, status TEXT NOT NULL DEFAULT 'active', created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now())",
    "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(owner_user_id,name))",
    "CREATE TABLE IF NOT EXISTS project_members (project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, role TEXT NOT NULL, PRIMARY KEY(project_id,user_id))",
    "CREATE TABLE IF NOT EXISTS roles (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
    "CREATE TABLE IF NOT EXISTS permissions (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
    "CREATE TABLE IF NOT EXISTS role_permissions (role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE, permission_id TEXT NOT NULL REFERENCES permissions(id) ON DELETE CASCADE, PRIMARY KEY(role_id,permission_id))",
    "CREATE TABLE IF NOT EXISTS admin_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, token_hash TEXT NOT NULL UNIQUE, expires_at TIMESTAMPTZ NOT NULL, revoked_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT now())",
    "ALTER TABLE admin_sessions ADD COLUMN IF NOT EXISTS user_id TEXT",
    "ALTER TABLE admin_sessions ADD COLUMN IF NOT EXISTS token_hash TEXT",
    "ALTER TABLE admin_sessions ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
    "ALTER TABLE admin_sessions ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ",
    "ALTER TABLE admin_sessions ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now()",
    """DO $$ BEGIN
       IF EXISTS (SELECT 1 FROM admin_sessions WHERE user_id IS NULL OR token_hash IS NULL OR expires_at IS NULL) THEN
         RAISE EXCEPTION 'admin_sessions contains rows that cannot be safely upgraded';
       END IF;
       ALTER TABLE admin_sessions ALTER COLUMN user_id SET NOT NULL;
       ALTER TABLE admin_sessions ALTER COLUMN token_hash SET NOT NULL;
       ALTER TABLE admin_sessions ALTER COLUMN expires_at SET NOT NULL;
       IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='admin_sessions'::regclass AND contype='u' AND conkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid='admin_sessions'::regclass AND attname='token_hash')]::smallint[]) THEN
         ALTER TABLE admin_sessions ADD CONSTRAINT admin_sessions_token_hash_key UNIQUE(token_hash);
       END IF;
     END $$""",
    "CREATE INDEX IF NOT EXISTS idx_admin_sessions_user_expiry ON admin_sessions (user_id,expires_at)",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS project_id TEXT REFERENCES projects(id) ON DELETE SET NULL",
    "CREATE INDEX IF NOT EXISTS idx_api_keys_project_id ON api_keys (project_id)",
    "CREATE TABLE IF NOT EXISTS audit_events (id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), actor_user_id TEXT, action TEXT NOT NULL, target_type TEXT, target_id TEXT, project_id TEXT, ok BOOLEAN NOT NULL DEFAULT true, detail JSONB NOT NULL DEFAULT '{}'::jsonb, ip TEXT, user_agent TEXT)",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS project_id TEXT",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS ok BOOLEAN NOT NULL DEFAULT true",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS ip TEXT",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS user_agent TEXT",
    """
    DO $$
    DECLARE
      spec RECORD;
      dep RECORD;
      existing_name TEXT;
      existing_cols SMALLINT[];
      table_oid OID;
      expected_cols SMALLINT[];
      child_att SMALLINT;
      column_sql TEXT;
      needs_reconcile BOOLEAN := false;
    BEGIN
      -- A wrong parent PK can have dependent FKs. Detect any PK mismatch first,
      -- then temporarily remove only the known RBAC/API-key FK relationships;
      -- the canonical FK migration below rebuilds and validates them.
      FOR spec IN SELECT * FROM (VALUES
        ('users',ARRAY['id']::TEXT[],'users_pkey'),
        ('projects',ARRAY['id']::TEXT[],'projects_pkey'),
        ('project_members',ARRAY['project_id','user_id']::TEXT[],'project_members_pkey'),
        ('roles',ARRAY['id']::TEXT[],'roles_pkey'),
        ('permissions',ARRAY['id']::TEXT[],'permissions_pkey'),
        ('role_permissions',ARRAY['role_id','permission_id']::TEXT[],'role_permissions_pkey'),
        ('admin_sessions',ARRAY['id']::TEXT[],'admin_sessions_pkey'),
        ('audit_events',ARRAY['id']::TEXT[],'audit_events_pkey')
      ) AS v(table_name,column_names,canonical_name)
      LOOP
        table_oid := to_regclass(format('%I.%I',current_schema(),spec.table_name));
        IF table_oid IS NULL THEN RAISE EXCEPTION 'required PK table missing for %',spec.canonical_name; END IF;
        SELECT array_agg(a.attnum ORDER BY u.ord)::SMALLINT[] INTO expected_cols
          FROM unnest(spec.column_names) WITH ORDINALITY AS u(column_name,ord)
          JOIN pg_attribute a ON a.attrelid=table_oid AND a.attname=u.column_name AND NOT a.attisdropped;
        IF expected_cols IS NULL OR cardinality(expected_cols)<>cardinality(spec.column_names) THEN
          RAISE EXCEPTION 'required PK column missing for %',spec.canonical_name;
        END IF;
        existing_name := NULL; existing_cols := NULL;
        SELECT conname,conkey INTO existing_name,existing_cols FROM pg_constraint
         WHERE conrelid=table_oid AND contype='p' LIMIT 1;
        IF existing_name IS NULL OR existing_name<>spec.canonical_name OR existing_cols<>expected_cols THEN
          needs_reconcile := true;
        END IF;
      END LOOP;

      IF needs_reconcile THEN
        FOR spec IN SELECT * FROM (VALUES
          ('projects','owner_user_id'),('project_members','project_id'),('project_members','user_id'),
          ('role_permissions','role_id'),('role_permissions','permission_id'),
          ('admin_sessions','user_id'),('api_keys','project_id')
        ) AS v(table_name,column_name)
        LOOP
          table_oid := to_regclass(format('%I.%I',current_schema(),spec.table_name));
          IF table_oid IS NULL THEN CONTINUE; END IF;
          SELECT attnum INTO child_att FROM pg_attribute
           WHERE attrelid=table_oid AND attname=spec.column_name AND NOT attisdropped;
          FOR dep IN SELECT conname FROM pg_constraint
            WHERE conrelid=table_oid AND contype='f'
              AND conkey=ARRAY[child_att]::SMALLINT[]
          LOOP
            EXECUTE format('ALTER TABLE %I.%I DROP CONSTRAINT %I',current_schema(),spec.table_name,dep.conname);
          END LOOP;
        END LOOP;
      END IF;

      FOR spec IN SELECT * FROM (VALUES
        ('users',ARRAY['id']::TEXT[],'users_pkey'),
        ('projects',ARRAY['id']::TEXT[],'projects_pkey'),
        ('project_members',ARRAY['project_id','user_id']::TEXT[],'project_members_pkey'),
        ('roles',ARRAY['id']::TEXT[],'roles_pkey'),
        ('permissions',ARRAY['id']::TEXT[],'permissions_pkey'),
        ('role_permissions',ARRAY['role_id','permission_id']::TEXT[],'role_permissions_pkey'),
        ('admin_sessions',ARRAY['id']::TEXT[],'admin_sessions_pkey'),
        ('audit_events',ARRAY['id']::TEXT[],'audit_events_pkey')
      ) AS v(table_name,column_names,canonical_name)
      LOOP
        table_oid := to_regclass(format('%I.%I',current_schema(),spec.table_name));
        SELECT array_agg(a.attnum ORDER BY u.ord)::SMALLINT[],string_agg(format('%I',u.column_name),',' ORDER BY u.ord)
          INTO expected_cols,column_sql
          FROM unnest(spec.column_names) WITH ORDINALITY AS u(column_name,ord)
          JOIN pg_attribute a ON a.attrelid=table_oid AND a.attname=u.column_name AND NOT a.attisdropped;
        existing_name := NULL; existing_cols := NULL;
        SELECT conname,conkey INTO existing_name,existing_cols FROM pg_constraint
         WHERE conrelid=table_oid AND contype='p' LIMIT 1;
        IF existing_name IS NOT NULL AND (existing_name<>spec.canonical_name OR existing_cols<>expected_cols) THEN
          EXECUTE format('ALTER TABLE %I.%I DROP CONSTRAINT %I',current_schema(),spec.table_name,existing_name);
          existing_name := NULL; existing_cols := NULL;
        END IF;
        IF existing_name IS NULL THEN
          EXECUTE format('ALTER TABLE %I.%I ADD CONSTRAINT %I PRIMARY KEY (%s)',current_schema(),spec.table_name,spec.canonical_name,column_sql);
        END IF;
      END LOOP;
    END $$
    """,
    """
    DO $$
    DECLARE
      spec RECORD;
      item RECORD;
      table_oid OID;
      expected_cols SMALLINT[];
      column_sql TEXT;
      keep_found BOOLEAN;
    BEGIN
      FOR spec IN SELECT * FROM (VALUES
        ('users',ARRAY['username']::TEXT[],'users_username_key'),
        ('projects',ARRAY['owner_user_id','name']::TEXT[],'projects_owner_user_id_name_key'),
        ('roles',ARRAY['name']::TEXT[],'roles_name_key'),
        ('permissions',ARRAY['name']::TEXT[],'permissions_name_key'),
        ('admin_sessions',ARRAY['token_hash']::TEXT[],'admin_sessions_token_hash_key')
      ) AS v(table_name,column_names,canonical_name)
      LOOP
        table_oid := to_regclass(format('%I.%I',current_schema(),spec.table_name));
        IF table_oid IS NULL THEN RAISE EXCEPTION 'required UNIQUE table missing for %',spec.canonical_name; END IF;
        SELECT array_agg(a.attnum ORDER BY u.ord)::SMALLINT[],string_agg(format('%I',u.column_name),',' ORDER BY u.ord)
          INTO expected_cols,column_sql
          FROM unnest(spec.column_names) WITH ORDINALITY AS u(column_name,ord)
          JOIN pg_attribute a ON a.attrelid=table_oid AND a.attname=u.column_name AND NOT a.attisdropped;
        IF expected_cols IS NULL OR cardinality(expected_cols)<>cardinality(spec.column_names) THEN
          RAISE EXCEPTION 'required UNIQUE column missing for %',spec.canonical_name;
        END IF;
        keep_found := false;
        FOR item IN SELECT conname,conkey FROM pg_constraint
          WHERE conrelid=table_oid AND contype='u'
            AND (conname=spec.canonical_name OR conkey=expected_cols)
          ORDER BY conname
        LOOP
          IF NOT keep_found AND item.conname=spec.canonical_name AND item.conkey=expected_cols THEN
            keep_found := true;
          ELSE
            EXECUTE format('ALTER TABLE %I.%I DROP CONSTRAINT %I',current_schema(),spec.table_name,item.conname);
          END IF;
        END LOOP;
        -- Remove equivalent standalone unique indexes. Constraint-owned indexes
        -- are excluded and the canonical constraint is retained above.
        FOR item IN SELECT ci.relname
          FROM pg_index i JOIN pg_class ci ON ci.oid=i.indexrelid
         WHERE i.indrelid=table_oid AND i.indisunique AND NOT i.indisprimary
           AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid=i.indexrelid)
           AND (ci.relname=spec.canonical_name OR (i.indkey::TEXT=array_to_string(expected_cols,' ') AND i.indnkeyatts=cardinality(expected_cols)))
        LOOP
          EXECUTE format('DROP INDEX %I.%I',current_schema(),item.relname);
        END LOOP;
        IF NOT keep_found THEN
          EXECUTE format('ALTER TABLE %I.%I ADD CONSTRAINT %I UNIQUE (%s)',current_schema(),spec.table_name,spec.canonical_name,column_sql);
        END IF;
      END LOOP;
    END $$
    """,
    """
    DO $$
    DECLARE
      spec RECORD;
      fk RECORD;
      child_oid OID;
      parent_oid OID;
      child_att SMALLINT;
      parent_att SMALLINT;
      keep_found BOOLEAN;
      delete_clause TEXT;
    BEGIN
      FOR spec IN
        SELECT * FROM (VALUES
          ('projects','owner_user_id','users','id','fk_projects_owner','n'),
          ('project_members','project_id','projects','id','fk_members_project','c'),
          ('project_members','user_id','users','id','fk_members_user','c'),
          ('role_permissions','role_id','roles','id','fk_role_permissions_role','c'),
          ('role_permissions','permission_id','permissions','id','fk_role_permissions_permission','c'),
          ('admin_sessions','user_id','users','id','fk_admin_sessions_user','c'),
          ('api_keys','project_id','projects','id','fk_api_keys_project','n')
        ) AS v(child_table,child_column,parent_table,parent_column,canonical_name,delete_action)
      LOOP
        child_oid := to_regclass(format('%I.%I', current_schema(), spec.child_table));
        parent_oid := to_regclass(format('%I.%I', current_schema(), spec.parent_table));
        IF child_oid IS NULL OR parent_oid IS NULL THEN
          RAISE EXCEPTION 'required FK table missing for %', spec.canonical_name;
        END IF;
        SELECT attnum INTO child_att FROM pg_attribute
         WHERE attrelid=child_oid AND attname=spec.child_column AND NOT attisdropped;
        SELECT attnum INTO parent_att FROM pg_attribute
         WHERE attrelid=parent_oid AND attname=spec.parent_column AND NOT attisdropped;
        IF child_att IS NULL OR parent_att IS NULL THEN
          RAISE EXCEPTION 'required FK column missing for %', spec.canonical_name;
        END IF;

        keep_found := false;
        FOR fk IN
          SELECT conname,confrelid,confkey,confdeltype,convalidated
            FROM pg_constraint
           WHERE conrelid=child_oid AND contype='f'
             AND (conname=spec.canonical_name OR conkey=ARRAY[child_att]::smallint[])
           ORDER BY conname
        LOOP
          IF NOT keep_found
             AND fk.conname=spec.canonical_name
             AND fk.confrelid=parent_oid
             AND fk.confkey=ARRAY[parent_att]::smallint[]
             AND fk.confdeltype::text=spec.delete_action THEN
            keep_found := true;
            IF NOT fk.convalidated THEN
              EXECUTE format('ALTER TABLE %I.%I VALIDATE CONSTRAINT %I', current_schema(), spec.child_table, fk.conname);
            END IF;
          ELSE
            EXECUTE format('ALTER TABLE %I.%I DROP CONSTRAINT %I', current_schema(), spec.child_table, fk.conname);
          END IF;
        END LOOP;

        IF NOT keep_found THEN
          delete_clause := CASE spec.delete_action
            WHEN 'c' THEN 'CASCADE'
            WHEN 'n' THEN 'SET NULL'
            ELSE NULL
          END;
          IF delete_clause IS NULL THEN
            RAISE EXCEPTION 'unsupported FK delete action for %', spec.canonical_name;
          END IF;
          EXECUTE format(
            'ALTER TABLE %I.%I ADD CONSTRAINT %I FOREIGN KEY (%I) REFERENCES %I.%I (%I) ON DELETE %s NOT VALID',
            current_schema(),spec.child_table,spec.canonical_name,spec.child_column,
            current_schema(),spec.parent_table,spec.parent_column,delete_clause
          );
          EXECUTE format('ALTER TABLE %I.%I VALIDATE CONSTRAINT %I', current_schema(), spec.child_table, spec.canonical_name);
        END IF;
      END LOOP;
    END $$
    """,
    "INSERT INTO roles(id,name) VALUES ('super_admin','super_admin'),('admin','admin'),('operator','operator'),('viewer','viewer') ON CONFLICT(name) DO NOTHING",
    "INSERT INTO permissions(id,name) VALUES ('auth.session','auth.session'),('auth.change_password','auth.change_password'),('auth.logout','auth.logout'),('accounts.read','accounts.read'),('accounts.write','accounts.write'),('users.read','users.read'),('users.write','users.write'),('projects.read','projects.read'),('projects.write','projects.write'),('roles.read','roles.read'),('roles.write','roles.write'),('workflows.read','workflows.read'),('workflows.write','workflows.write'),('vault.metadata.read','vault.metadata.read'),('audit.read','audit.read') ON CONFLICT(name) DO NOTHING",
    """INSERT INTO role_permissions(role_id,permission_id)
       SELECT r.id,p.id FROM roles r CROSS JOIN permissions p
       WHERE (r.name='super_admin') OR
         (r.name='admin' AND p.name IN ('accounts.read','accounts.write','users.read','users.write','projects.read','projects.write','roles.read','roles.write','workflows.read','workflows.write','vault.metadata.read','audit.read','auth.session','auth.change_password','auth.logout')) OR
         (r.name='operator' AND p.name IN ('accounts.read','accounts.write','projects.read','workflows.read','workflows.write','auth.session','auth.change_password','auth.logout')) OR
         (r.name='viewer' AND p.name IN ('accounts.read','projects.read','workflows.read','auth.session','auth.change_password','auth.logout'))
       ON CONFLICT DO NOTHING""",
    # Phase 1.1 — user lockout columns
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS failed_login_attempts INT NOT NULL DEFAULT 0",
    "CREATE INDEX IF NOT EXISTS idx_users_locked ON users (locked_until) WHERE locked_until IS NOT NULL",
    # Phase 1.2 — Credential Vault V2
    """
    CREATE TABLE IF NOT EXISTS vault_key_versions (
      kek_id TEXT NOT NULL,
      kek_version INT NOT NULL,
      provider TEXT NOT NULL DEFAULT 'secret_file',
      status TEXT NOT NULL DEFAULT 'active',
      algorithm TEXT NOT NULL DEFAULT 'AES-256-GCM',
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      activated_at TIMESTAMPTZ,
      retired_at TIMESTAMPTZ,
      metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
      PRIMARY KEY (kek_id, kek_version),
      CONSTRAINT vault_key_versions_status_check CHECK (status IN ('active','decrypt_only','retired','revoked')),
      CONSTRAINT vault_key_versions_version_check CHECK (kek_version >= 1)
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_vault_key_versions_one_active ON vault_key_versions ((status)) WHERE status = 'active'",
    """
    DO $$
    DECLARE
      pred text;
      is_unique boolean;
      expr text;
      nkeys int;
      key_attname text;
      pred_norm text;
      expr_norm text;
      ok boolean := false;
    BEGIN
      SELECT i.indisunique,
             pg_get_expr(i.indpred, i.indrelid),
             pg_get_expr(i.indexprs, i.indrelid),
             i.indnkeyatts
        INTO is_unique, pred, expr, nkeys
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
       WHERE i.indrelid='vault_key_versions'::regclass
         AND c.relname='idx_vault_key_versions_one_active';
      IF FOUND THEN
        SELECT a.attname INTO key_attname
          FROM pg_index i
          JOIN pg_class c ON c.oid=i.indexrelid
          JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum = ANY (i.indkey)
         WHERE c.relname='idx_vault_key_versions_one_active'
         LIMIT 1;
        pred_norm := lower(replace(coalesce(pred,''), ' ', ''));
        pred_norm := replace(replace(pred_norm, '::text', ''), '::character varying', '');
        expr_norm := lower(replace(coalesce(expr,''), ' ', ''));
        -- Exact predicate must be status=active (no OR/IN/decrypt_only)
        IF is_unique
           AND nkeys = 1
           AND replace(replace(replace(pred_norm, '(', ''), ')', ''), ' ', '') = $q$status='active'$q$
           AND (expr_norm LIKE '%status%' OR key_attname = 'status')
           AND position('decrypt_only' in pred_norm) = 0
           AND position('or' in pred_norm) = 0
           AND position('in(' in pred_norm) = 0
        THEN
          ok := true;
        END IF;
        IF NOT ok THEN
          DROP INDEX IF EXISTS idx_vault_key_versions_one_active;
          CREATE UNIQUE INDEX idx_vault_key_versions_one_active ON vault_key_versions ((status)) WHERE status = 'active';
        END IF;
      ELSE
        CREATE UNIQUE INDEX idx_vault_key_versions_one_active ON vault_key_versions ((status)) WHERE status = 'active';
      END IF;
    END $$
    """,

    """
    CREATE TABLE IF NOT EXISTS vault_secrets (
      id TEXT PRIMARY KEY,
      secret_type TEXT NOT NULL,
      owner_type TEXT NOT NULL,
      owner_id TEXT NOT NULL,
      project_id TEXT,
      allowed_purposes JSONB NOT NULL DEFAULT '[]'::jsonb,
      cipher_algorithm TEXT NOT NULL DEFAULT 'AES-256-GCM',
      aad_version INT NOT NULL DEFAULT 1,
      ciphertext TEXT,
      cipher_nonce TEXT,
      wrapped_dek TEXT,
      wrap_nonce TEXT,
      kek_id TEXT NOT NULL,
      kek_version INT NOT NULL,
      revision BIGINT NOT NULL DEFAULT 1,
      status TEXT NOT NULL DEFAULT 'active',
      created_by TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      rotated_at TIMESTAMPTZ,
      CONSTRAINT vault_secrets_status_check CHECK (status IN ('active','disabled','destroyed')),
      CONSTRAINT vault_secrets_revision_check CHECK (revision >= 1),
      CONSTRAINT vault_secrets_envelope_check CHECK (
        (status = 'destroyed' AND ciphertext IS NULL AND cipher_nonce IS NULL AND wrapped_dek IS NULL AND wrap_nonce IS NULL)
        OR
        (status <> 'destroyed' AND ciphertext IS NOT NULL AND cipher_nonce IS NOT NULL AND wrapped_dek IS NOT NULL AND wrap_nonce IS NOT NULL
         AND char_length(cipher_nonce) >= 8 AND char_length(wrap_nonce) >= 8)
      )
    )
    """,
    # Forward-fix older NOT NULL envelope columns to allow destroyed NULL envelopes
    "ALTER TABLE vault_secrets ALTER COLUMN ciphertext DROP NOT NULL",
    "ALTER TABLE vault_secrets ALTER COLUMN cipher_nonce DROP NOT NULL",
    "ALTER TABLE vault_secrets ALTER COLUMN wrapped_dek DROP NOT NULL",
    "ALTER TABLE vault_secrets ALTER COLUMN wrap_nonce DROP NOT NULL",
    """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname='vault_secrets_nonce_len_check'
      ) THEN
        ALTER TABLE vault_secrets DROP CONSTRAINT vault_secrets_nonce_len_check;
      END IF;
    END $$
    """,
    "CREATE INDEX IF NOT EXISTS idx_vault_secrets_owner ON vault_secrets (owner_type, owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_vault_secrets_project ON vault_secrets (project_id)",
    "CREATE INDEX IF NOT EXISTS idx_vault_secrets_kek ON vault_secrets (kek_id, kek_version)",
    # Canonical FKs
    """
    DO $$
    DECLARE
      child_cols text[];
      parent_cols text[];
      deltype text;
      validated boolean;
      ok boolean := false;
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='fk_vault_secrets_project') THEN
        ALTER TABLE vault_secrets
          ADD CONSTRAINT fk_vault_secrets_project
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE SET NULL NOT VALID;
        ALTER TABLE vault_secrets VALIDATE CONSTRAINT fk_vault_secrets_project;
      END IF;

      SELECT array_agg(a_child.attname ORDER BY ck.ord),
             array_agg(a_parent.attname ORDER BY ck.ord),
             c.confdeltype::text,
             c.convalidated
        INTO child_cols, parent_cols, deltype, validated
        FROM pg_constraint c
        JOIN unnest(c.conkey) WITH ORDINALITY AS ck(attnum, ord) ON true
        JOIN unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord) ON fk.ord=ck.ord
        JOIN pg_attribute a_child ON a_child.attrelid=c.conrelid AND a_child.attnum=ck.attnum
        JOIN pg_attribute a_parent ON a_parent.attrelid=c.confrelid AND a_parent.attnum=fk.attnum
       WHERE c.conrelid='vault_secrets'::regclass
         AND c.conname='fk_vault_secrets_kek'
         AND c.contype='f'
       GROUP BY c.oid, c.confdeltype, c.convalidated;
      IF FOUND THEN
        IF child_cols = ARRAY['kek_id','kek_version']
           AND parent_cols = ARRAY['kek_id','kek_version']
           AND deltype = 'r'
           AND validated THEN
          ok := true;
        END IF;
        IF NOT ok THEN
          ALTER TABLE vault_secrets DROP CONSTRAINT fk_vault_secrets_kek;
        END IF;
      END IF;
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='fk_vault_secrets_kek') THEN
        ALTER TABLE vault_secrets
          ADD CONSTRAINT fk_vault_secrets_kek
          FOREIGN KEY (kek_id, kek_version) REFERENCES vault_key_versions(kek_id, kek_version) ON DELETE RESTRICT NOT VALID;
        ALTER TABLE vault_secrets VALIDATE CONSTRAINT fk_vault_secrets_kek;
      END IF;
    END $$
    """,
    "ALTER TABLE provider_account_tokens ADD COLUMN IF NOT EXISTS access_secret_ref TEXT",
    "ALTER TABLE provider_account_tokens ADD COLUMN IF NOT EXISTS refresh_secret_ref TEXT",
    "INSERT INTO permissions(id,name) VALUES ('vault.write','vault.write'),('vault.rotate','vault.rotate') ON CONFLICT(name) DO NOTHING",
    """INSERT INTO role_permissions(role_id,permission_id)
       SELECT r.id,p.id FROM roles r CROSS JOIN permissions p
       WHERE (r.name='super_admin') OR
         (r.name='admin' AND p.name IN ('vault.metadata.read','vault.write','vault.rotate'))
       ON CONFLICT DO NOTHING""",
    # ── Phase E: Persistent Workflow ────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS workflow_jobs (
      id TEXT PRIMARY KEY,
      job_type TEXT NOT NULL,
      queue TEXT NOT NULL DEFAULT 'default',
      status TEXT NOT NULL DEFAULT 'queued',
      priority INT NOT NULL DEFAULT 100,
      idempotency_key TEXT,
      owner_user_id TEXT,
      project_id TEXT,
      payload_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
      result_reference JSONB NOT NULL DEFAULT '{}'::jsonb,
      current_step TEXT,
      progress_current INT NOT NULL DEFAULT 0,
      progress_total INT NOT NULL DEFAULT 0,
      attempt INT NOT NULL DEFAULT 0,
      max_attempts INT NOT NULL DEFAULT 5,
      next_run_at TIMESTAMPTZ,
      lease_owner TEXT,
      lease_expires_at TIMESTAMPTZ,
      cancel_requested BOOLEAN NOT NULL DEFAULT false,
      last_error_code TEXT,
      last_error_redacted TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      finished_at TIMESTAMPTZ,
      CONSTRAINT workflow_jobs_status_check CHECK (
        status IN ('queued','leased','running','waiting_external','retry_wait','completed','failed','cancel_requested','cancelled','dead_letter')
      ),
      CONSTRAINT workflow_jobs_attempt_check CHECK (attempt >= 0 AND max_attempts >= 1),
      CONSTRAINT workflow_jobs_progress_check CHECK (progress_current >= 0 AND progress_total >= 0)
    )
    """,
    # Add lease fencing columns (idempotent ALTER)
    """ALTER TABLE workflow_jobs ADD COLUMN IF NOT EXISTS lease_token TEXT""",
    """ALTER TABLE workflow_jobs ADD COLUMN IF NOT EXISTS lease_version BIGINT NOT NULL DEFAULT 0""",
    """ALTER TABLE workflow_jobs ADD COLUMN IF NOT EXISTS dispatch_version BIGINT NOT NULL DEFAULT 0""",
    """ALTER TABLE workflow_jobs ADD COLUMN IF NOT EXISTS idempotency_scope_type TEXT""",
    """ALTER TABLE workflow_jobs ADD COLUMN IF NOT EXISTS idempotency_scope_id TEXT""",
    # Drop old idempotency unique index (replaced with scoped version)
    """DROP INDEX IF EXISTS idx_workflow_jobs_idempotency""",
    # Scoped idempotency unique index
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_jobs_idempotency_scoped
       ON workflow_jobs (COALESCE(idempotency_scope_type,''), COALESCE(idempotency_scope_id,''), job_type, idempotency_key)
       WHERE idempotency_key IS NOT NULL""",
    "CREATE INDEX IF NOT EXISTS idx_workflow_jobs_claim ON workflow_jobs (status, queue, priority, next_run_at, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_workflow_jobs_lease ON workflow_jobs (lease_expires_at) WHERE status IN ('leased','running','waiting_external')",
    "CREATE INDEX IF NOT EXISTS idx_workflow_jobs_project ON workflow_jobs (project_id, created_at DESC)",
    # Add payload_hash for idempotency conflict detection
    """ALTER TABLE workflow_jobs ADD COLUMN IF NOT EXISTS payload_hash TEXT""",
    """
    CREATE TABLE IF NOT EXISTS workflow_steps (
      id TEXT PRIMARY KEY,
      job_id TEXT NOT NULL REFERENCES workflow_jobs(id) ON DELETE CASCADE,
      step_name TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',
      attempt INT NOT NULL DEFAULT 0,
      idempotency_key TEXT NOT NULL,
      input_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
      output_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
      error_code TEXT,
      error_redacted TEXT,
      started_at TIMESTAMPTZ,
      finished_at TIMESTAMPTZ,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (job_id, step_name, attempt),
      UNIQUE (idempotency_key),
      CONSTRAINT workflow_steps_status_check CHECK (
        status IN ('pending','running','completed','failed','skipped','cancelled')
      )
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_steps_job ON workflow_steps (job_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS workflow_events (
      id BIGSERIAL PRIMARY KEY,
      job_id TEXT NOT NULL REFERENCES workflow_jobs(id) ON DELETE CASCADE,
      event_type TEXT NOT NULL,
      step_name TEXT,
      detail JSONB NOT NULL DEFAULT '{}'::jsonb,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_events_job ON workflow_events (job_id, id)",
    """
    CREATE TABLE IF NOT EXISTS workflow_dead_letters (
      id TEXT PRIMARY KEY,
      job_id TEXT NOT NULL UNIQUE REFERENCES workflow_jobs(id) ON DELETE CASCADE,
      job_type TEXT NOT NULL,
      queue TEXT NOT NULL,
      last_error_code TEXT,
      last_error_redacted TEXT,
      payload_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
      attempts INT NOT NULL DEFAULT 0,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workflow_attempts (
      id TEXT PRIMARY KEY,
      job_id TEXT NOT NULL REFERENCES workflow_jobs(id) ON DELETE CASCADE,
      attempt_no INT NOT NULL,
      lease_owner TEXT NOT NULL,
      lease_token TEXT NOT NULL,
      lease_version BIGINT NOT NULL,
      status TEXT NOT NULL DEFAULT 'running',
      started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      last_heartbeat_at TIMESTAMPTZ,
      lease_expires_at TIMESTAMPTZ,
      finished_at TIMESTAMPTZ,
      error_code TEXT,
      error_redacted TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (job_id, attempt_no),
      UNIQUE (job_id, lease_version),
      CONSTRAINT workflow_attempts_status_check CHECK (
        status IN ('running','completed','failed','cancelled')
      )
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_attempts_job ON workflow_attempts (job_id, attempt_no DESC)",
    """
    CREATE TABLE IF NOT EXISTS workflow_dispatch_outbox (
      id TEXT PRIMARY KEY,
      job_id TEXT NOT NULL REFERENCES workflow_jobs(id) ON DELETE CASCADE,
      queue TEXT NOT NULL DEFAULT 'default',
      dispatch_version BIGINT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',
      stream_entry_id TEXT,
      attempts INT NOT NULL DEFAULT 0,
      next_attempt_at TIMESTAMPTZ,
      lease_owner TEXT,
      lease_token TEXT,
      lease_expires_at TIMESTAMPTZ,
      last_error_code TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      published_at TIMESTAMPTZ,
      UNIQUE (job_id, dispatch_version),
      CONSTRAINT workflow_dispatch_outbox_status_check CHECK (
        status IN ('pending','publishing','published','failed')
      )
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_dispatch_outbox_claim ON workflow_dispatch_outbox (status, next_attempt_at, created_at) WHERE status='pending'",
    """
    CREATE TABLE IF NOT EXISTS delivery_jobs (
      id TEXT PRIMARY KEY,
      source_type TEXT NOT NULL,
      source_id TEXT NOT NULL,
      destination_type TEXT NOT NULL,
      project_id TEXT,
      status TEXT NOT NULL DEFAULT 'pending',
      idempotency_key TEXT NOT NULL,
      payload_reference JSONB NOT NULL DEFAULT '{}'::jsonb,
      attempt INT NOT NULL DEFAULT 0,
      max_attempts INT NOT NULL DEFAULT 5,
      next_run_at TIMESTAMPTZ,
      lease_owner TEXT,
      lease_token TEXT,
      lease_version BIGINT NOT NULL DEFAULT 0,
      lease_expires_at TIMESTAMPTZ,
      last_error_code TEXT,
      last_error_redacted TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      finished_at TIMESTAMPTZ,
      UNIQUE (destination_type, idempotency_key),
      CONSTRAINT delivery_jobs_status_check CHECK (
        status IN ('pending','leased','delivering','retry_wait','delivered','failed','dead_letter','cancelled')
      )
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_delivery_jobs_claim ON delivery_jobs (status, destination_type, next_run_at, created_at)",
    "INSERT INTO permissions(id,name) VALUES ('workflows.read','workflows.read'),('workflows.write','workflows.write') ON CONFLICT(name) DO NOTHING",
    """INSERT INTO role_permissions(role_id,permission_id)
       SELECT r.id,p.id FROM roles r CROSS JOIN permissions p
       WHERE (r.name='super_admin') OR
         (r.name='admin' AND p.name IN ('workflows.read','workflows.write')) OR
         (r.name='operator' AND p.name IN ('workflows.read','workflows.write')) OR
         (r.name='viewer' AND p.name IN ('workflows.read'))
       ON CONFLICT DO NOTHING""",
)


# Migration policy is deliberately explicit and deterministic. Core DDL, data
# repairs and uniqueness constraints are required. Ordinary performance indexes
# are best-effort so an old partial schema can still receive later forward fixes;
# their failures remain observable and are retried on every process start.
def _migration_required(stmt: str) -> bool:
    normalized = " ".join(str(stmt or "").split()).upper()
    # Ordinary non-unique indexes are best-effort. Unique indexes are required.
    if normalized.startswith("CREATE UNIQUE INDEX"):
        return True
    return not normalized.startswith("CREATE INDEX IF NOT EXISTS ")


def _migration_name(index: int, stmt: str) -> str:
    normalized = " ".join(str(stmt or "").split())
    patterns = (
        (r"(?i)^ALTER TABLE ([A-Za-z0-9_]+) ADD COLUMN IF NOT EXISTS ([A-Za-z0-9_]+)", "alter_column"),
        (r"(?i)^CREATE TABLE IF NOT EXISTS ([A-Za-z0-9_]+)", "create_table"),
        (r"(?i)^CREATE(?: UNIQUE)? INDEX IF NOT EXISTS ([A-Za-z0-9_]+)", "create_index"),
        (r"(?i)^UPDATE ([A-Za-z0-9_]+)", "data_repair"),
    )
    for pattern, kind in patterns:
        match = re.match(pattern, normalized)
        if match:
            return f"{index}:{kind}:" + ".".join(match.groups())
    return f"{index}:migration"


def _migration_error(exc: Exception) -> str:
    """Return a value-free diagnostic safe for startup logs."""
    code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "unknown"
    return f"{exc.__class__.__name__}[{code}]"


_REQUIRED_SCHEMA_COLUMNS: dict[str, frozenset[str]] = {
    "accounts": frozenset({"id", "payload", "expires_at", "updated_at"}),
    "api_keys": frozenset({"id", "key_hash", "enabled", "project_id", "prompt_tokens_total", "completion_tokens_total", "total_tokens_total"}),
    "account_pool": frozenset({"account_id", "enabled", "pool_status", "cooldown_until", "cooldown_count", "extra", "prompt_tokens_total", "completion_tokens_total", "total_tokens_total"}),
    "admin_audit_logs": frozenset({"id", "created_at", "action", "detail", "ok"}),
    "task_logs": frozenset({"id", "kind", "status", "detail", "progress_done", "progress_total"}),
    "usage_daily": frozenset({"day", "dim", "dim_id", "requests", "total_tokens"}),
    "usage_events": frozenset({"id", "created_at", "ok", "total_tokens", "ttft_ms", "detail"}),
    "models": frozenset({"id", "owned_by", "hidden", "extra", "sort_order"}),
    "provider_accounts": frozenset({"id", "provider", "account_type", "email", "status", "enabled", "usage_count", "cooldown_until", "metadata", "updated_at"}),
    "provider_account_tokens": frozenset({"account_id", "access_ciphertext", "refresh_ciphertext", "expires_at", "key_id", "key_version", "token_version", "updated_at", "access_secret_ref", "refresh_secret_ref"}),
    "vault_key_versions": frozenset({"kek_id", "kek_version", "provider", "status", "algorithm", "created_at"}),
    "vault_secrets": frozenset({"id", "secret_type", "owner_type", "owner_id", "project_id", "allowed_purposes", "cipher_algorithm", "aad_version", "ciphertext", "cipher_nonce", "wrapped_dek", "wrap_nonce", "kek_id", "kek_version", "revision", "status"}),
    "provider_model_specs": frozenset({"provider", "id", "upstream_id", "capabilities", "priority", "enabled", "metadata"}),
    "media_tasks": frozenset({"id", "provider", "kind", "status", "idempotency_key", "request_redacted", "result", "cancel_requested"}),
    "outlook_provisioning_jobs": frozenset({"id", "tenant_id", "verified_domain", "pool_id", "status", "request_key", "profile"}),
    "outlook_provisioning_items": frozenset({"id", "job_id", "upn", "status", "idempotency_key", "mail_credential_ref"}),
    "users": frozenset({"id", "username", "password_hash", "role", "must_change_password", "status", "locked_until", "failed_login_attempts"}),
    "projects": frozenset({"id", "name", "owner_user_id"}),
    "project_members": frozenset({"project_id", "user_id", "role"}),
    "roles": frozenset({"id", "name"}),
    "permissions": frozenset({"id", "name"}),
    "role_permissions": frozenset({"role_id", "permission_id"}),
    "admin_sessions": frozenset({"id", "user_id", "token_hash", "expires_at", "revoked_at", "created_at"}),
    "audit_events": frozenset({"id", "actor_user_id", "action", "project_id", "ok", "detail", "ip", "user_agent"}),
    "workflow_jobs": frozenset({
        "id", "job_type", "queue", "status", "priority", "idempotency_key",
        "owner_user_id", "project_id", "payload_redacted", "result_reference",
        "current_step", "progress_current", "progress_total", "attempt", "max_attempts",
        "next_run_at", "lease_owner", "lease_token", "lease_version", "lease_expires_at",
        "dispatch_version", "idempotency_scope_type", "idempotency_scope_id",
        "cancel_requested",
        "last_error_code", "last_error_redacted", "created_at", "updated_at", "finished_at",
    }),
    "workflow_steps": frozenset({
        "id", "job_id", "step_name", "status", "attempt", "idempotency_key",
        "input_redacted", "output_redacted", "error_code", "error_redacted",
        "started_at", "finished_at", "created_at",
    }),
    "workflow_events": frozenset({"id", "job_id", "event_type", "step_name", "detail", "created_at"}),
    "workflow_dead_letters": frozenset({
        "id", "job_id", "job_type", "queue", "last_error_code", "last_error_redacted",
        "payload_redacted", "attempts", "created_at",
    }),
    "workflow_attempts": frozenset({
        "id", "job_id", "attempt_no", "lease_owner", "lease_token", "lease_version",
        "status", "started_at", "last_heartbeat_at", "lease_expires_at",
        "finished_at", "error_code", "error_redacted", "created_at",
    }),
    "workflow_dispatch_outbox": frozenset({
        "id", "job_id", "queue", "dispatch_version", "status", "stream_entry_id",
        "attempts", "next_attempt_at", "lease_owner", "lease_token", "lease_expires_at",
        "last_error_code", "created_at", "updated_at", "published_at",
    }),
    "delivery_jobs": frozenset({
        "id", "source_type", "source_id", "destination_type", "project_id",
        "status", "idempotency_key", "payload_reference",
        "attempt", "max_attempts", "next_run_at",
        "lease_owner", "lease_token", "lease_version", "lease_expires_at",
        "last_error_code", "last_error_redacted", "created_at", "updated_at", "finished_at",
    }),
}


_REQUIRED_PRIMARY_KEYS = (
    ("provider_accounts", ("id",), "provider_accounts_pkey"),
    ("provider_account_tokens", ("account_id",), "provider_account_tokens_pkey"),
    ("provider_model_specs", ("provider", "id"), "provider_model_specs_pkey"),
    ("media_tasks", ("id",), "media_tasks_pkey"),
    ("outlook_provisioning_jobs", ("id",), "outlook_provisioning_jobs_pkey"),
    ("outlook_provisioning_items", ("id",), "outlook_provisioning_items_pkey"),
    ("users", ("id",), "users_pkey"),
    ("projects", ("id",), "projects_pkey"),
    ("project_members", ("project_id", "user_id"), "project_members_pkey"),
    ("roles", ("id",), "roles_pkey"),
    ("permissions", ("id",), "permissions_pkey"),
    ("role_permissions", ("role_id", "permission_id"), "role_permissions_pkey"),
    ("admin_sessions", ("id",), "admin_sessions_pkey"),
    ("audit_events", ("id",), "audit_events_pkey"),
    ("vault_key_versions", ("kek_id", "kek_version"), "vault_key_versions_pkey"),
    ("vault_secrets", ("id",), "vault_secrets_pkey"),
    ("workflow_jobs", ("id",), "workflow_jobs_pkey"),
    ("workflow_steps", ("id",), "workflow_steps_pkey"),
    ("workflow_events", ("id",), "workflow_events_pkey"),
    ("workflow_dead_letters", ("id",), "workflow_dead_letters_pkey"),
    ("workflow_attempts", ("id",), "workflow_attempts_pkey"),
    ("workflow_dispatch_outbox", ("id",), "workflow_dispatch_outbox_pkey"),
    ("delivery_jobs", ("id",), "delivery_jobs_pkey"),
)

_REQUIRED_UNIQUES = (
    ("users", ("username",), "users_username_key"),
    ("projects", ("owner_user_id", "name"), "projects_owner_user_id_name_key"),
    ("roles", ("name",), "roles_name_key"),
    ("permissions", ("name",), "permissions_name_key"),
    ("admin_sessions", ("token_hash",), "admin_sessions_token_hash_key"),
    ("workflow_attempts", ("job_id", "attempt_no"), "workflow_attempts_job_id_attempt_no_key"),
    ("workflow_attempts", ("job_id", "lease_version"), "workflow_attempts_job_id_lease_version_key"),
    ("workflow_dispatch_outbox", ("job_id", "dispatch_version"), "workflow_dispatch_outbox_job_id_dispatch_version_key"),
    ("delivery_jobs", ("destination_type", "idempotency_key"), "delivery_jobs_destination_type_idempotency_key_key"),
)

_REQUIRED_FOREIGN_KEYS = (
    ("provider_account_tokens", "account_id", "provider_accounts", "id", "c", None),
    ("outlook_provisioning_items", "job_id", "outlook_provisioning_jobs", "id", "c", None),
    ("projects", "owner_user_id", "users", "id", "n", "fk_projects_owner"),
    ("project_members", "project_id", "projects", "id", "c", "fk_members_project"),
    ("project_members", "user_id", "users", "id", "c", "fk_members_user"),
    ("role_permissions", "role_id", "roles", "id", "c", "fk_role_permissions_role"),
    ("role_permissions", "permission_id", "permissions", "id", "c", "fk_role_permissions_permission"),
    ("admin_sessions", "user_id", "users", "id", "c", "fk_admin_sessions_user"),
    ("api_keys", "project_id", "projects", "id", "n", "fk_api_keys_project"),
    ("vault_secrets", "project_id", "projects", "id", "n", "fk_vault_secrets_project"),
    ("workflow_steps", "job_id", "workflow_jobs", "id", "c", None),
    ("workflow_events", "job_id", "workflow_jobs", "id", "c", None),
    ("workflow_dead_letters", "job_id", "workflow_jobs", "id", "c", None),
    ("workflow_attempts", "job_id", "workflow_jobs", "id", "c", None),
    ("workflow_dispatch_outbox", "job_id", "workflow_jobs", "id", "c", None),
)



# ── Vault V2 envelope CHECK: single canonical definition ────────────────────
# status=destroyed  → all four envelope fields IS NULL
# status<>destroyed → all four envelope fields IS NOT NULL + nonce length >= 8
# No third branch, no OR TRUE / AND FALSE, no wider predicates.
VAULT_SECRETS_ENVELOPE_CHECK_EXPR = (
    "(status = 'destroyed' AND ciphertext IS NULL AND cipher_nonce IS NULL "
    "AND wrapped_dek IS NULL AND wrap_nonce IS NULL) OR "
    "(status <> 'destroyed' AND ciphertext IS NOT NULL AND cipher_nonce IS NOT NULL "
    "AND wrapped_dek IS NOT NULL AND wrap_nonce IS NOT NULL "
    "AND char_length(cipher_nonce) >= 8 AND char_length(wrap_nonce) >= 8)"
)


def _normalize_check_expr(expr: str) -> str:
    """Structural fingerprint of a CHECK expression.

    Parses AND/OR boolean structure and re-serializes without redundant
    parentheses. Whitespace, case, leading CHECK, and ::text casts are
    normalized. Extra branches (e.g. OR TRUE), AND FALSE, swapped
    grouping, and missing atoms all change the fingerprint.

    Internal parentheses that only wrap atoms are dropped; parentheses
    that change AND/OR association are preserved via AST structure.
    """
    raw = str(expr or "").strip()
    if not raw:
        return ""
    s = raw.lower()
    if s.startswith("check"):
        s = s[5:].lstrip()
    s = s.replace("::text", "").replace("::character varying", "")
    s = s.replace("!=", "<>")

    # Tokenize
    tokens: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "()":
            tokens.append(ch)
            i += 1
            continue
        if ch in "'\"":
            q = ch
            j = i + 1
            while j < n and s[j] != q:
                if s[j] == "\\":
                    j += 2
                    continue
                j += 1
            j = min(j + 1, n)
            tokens.append(s[i:j].replace('"', "'"))
            i = j
            continue
        if ch.isalnum() or ch == "_":
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            tokens.append(s[i:j])
            i = j
            continue
        # multi-char ops
        if s.startswith("<>", i) or s.startswith(">=", i) or s.startswith("<=", i):
            tokens.append(s[i:i+2])
            i += 2
            continue
        if ch in "=<>":
            tokens.append(ch)
            i += 1
            continue
        # unknown single char
        tokens.append(ch)
        i += 1

    # Recursive descent: or → and → primary
    pos = 0

    def peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def bump() -> str:
        nonlocal pos
        tok = tokens[pos]
        pos += 1
        return tok

    def parse_primary():
        nonlocal pos
        if peek() == "(":
            bump()
            node = parse_or()
            if peek() == ")":
                bump()
            return node
        # atom: consume until AND/OR/)/EOF at this level
        parts: list[str] = []
        while peek() is not None and peek() not in ("and", "or", ")"):
            if peek() == "(":
                # nested function call or group inside atom — parse as primary group
                parts.append("(")
                bump()
                # re-enter for parenthesized subexpression content as flat tokens until matching )
                depth = 1
                while peek() is not None and depth:
                    t0 = bump()
                    if t0 == "(":
                        depth += 1
                    elif t0 == ")":
                        depth -= 1
                    if depth:
                        parts.append(t0)
                parts.append(")")
            else:
                parts.append(bump())
        return ("atom", "".join(parts))

    def parse_and():
        nodes = [parse_primary()]
        while peek() == "and":
            bump()
            nodes.append(parse_primary())
        if len(nodes) == 1:
            return nodes[0]
        return ("and", tuple(nodes))

    def parse_or():
        nodes = [parse_and()]
        while peek() == "or":
            bump()
            nodes.append(parse_and())
        if len(nodes) == 1:
            return nodes[0]
        return ("or", tuple(nodes))

    try:
        tree = parse_or()
        if pos != len(tokens):
            # trailing garbage — include in fingerprint so it cannot match
            tree = ("trailing", tree, tuple(tokens[pos:]))
    except Exception:
        # unparseable: fall back to whitespace-stripped form (fail closed vs canonical)
        return "".join(s.split())

    def ser(node) -> str:
        kind = node[0]
        if kind == "atom":
            return node[1]
        if kind == "and":
            return "(" + " and ".join(ser(c) for c in node[1]) + ")"
        if kind == "or":
            return "(" + " or ".join(ser(c) for c in node[1]) + ")"
        if kind == "trailing":
            return ser(node[1]) + "|" + "".join(node[2])
        return str(node)

    # Final compact form without spaces for stable equality
    return "".join(ser(tree).split())


def _vault_envelope_check_fingerprint() -> str:

    return _normalize_check_expr(VAULT_SECRETS_ENVELOPE_CHECK_EXPR)


def _vault_envelope_check_fingerprint() -> str:
    return _normalize_check_expr(VAULT_SECRETS_ENVELOPE_CHECK_EXPR)


def _read_vault_envelope_check(cur: Any) -> tuple[str | None, bool | None]:
    """Return (pg_get_constraintdef, convalidated) or (None, None) if missing."""
    cur.execute(
        """SELECT pg_get_constraintdef(oid), convalidated
             FROM pg_constraint
            WHERE conrelid='vault_secrets'::regclass
              AND conname='vault_secrets_envelope_check'
              AND contype='c'"""
    )
    row = cur.fetchone()
    if not row:
        return None, None
    return (None if row[0] is None else str(row[0])), bool(row[1])


def _vault_envelope_check_is_canonical(cur: Any) -> bool:
    defn, validated = _read_vault_envelope_check(cur)
    if defn is None or not validated:
        return False
    return _normalize_check_expr(defn) == _vault_envelope_check_fingerprint()


def _reconcile_vault_envelope_check(cur: Any) -> None:
    """DROP non-canonical/missing envelope CHECK and ADD the single canonical form.

    Required: dirty data that violates the canonical CHECK fails closed here.
    """
    cur.execute(
        """SELECT 1 FROM pg_constraint
            WHERE conrelid='vault_secrets'::regclass
              AND conname='vault_secrets_envelope_check'"""
    )
    if cur.fetchone():
        if _vault_envelope_check_is_canonical(cur):
            return
        cur.execute("ALTER TABLE vault_secrets DROP CONSTRAINT vault_secrets_envelope_check")
    cur.execute(
        f"ALTER TABLE vault_secrets ADD CONSTRAINT vault_secrets_envelope_check "
        f"CHECK ({VAULT_SECRETS_ENVELOPE_CHECK_EXPR})"
    )


def _schema_postcondition_errors(cur: Any) -> list[str]:
    """Validate structural invariants without reading application row values."""
    cur.execute(
        """SELECT table_name,column_name,data_type,is_nullable,column_default
             FROM information_schema.columns
            WHERE table_schema=current_schema()"""
    )
    columns: dict[str, dict[str, tuple[str, str, str | None]]] = {}
    for table, column, data_type, nullable, default in cur.fetchall():
        columns.setdefault(str(table), {})[str(column)] = (
            str(data_type), str(nullable), None if default is None else str(default)
        )

    errors: list[str] = []
    for table, required_columns in _REQUIRED_SCHEMA_COLUMNS.items():
        actual = columns.get(table)
        if actual is None:
            errors.append(f"missing_table:{table}")
            continue
        for column in sorted(required_columns - actual.keys()):
            errors.append(f"missing_column:{table}.{column}")

    token = columns.get("provider_account_tokens", {}).get("token_version")
    if token is not None:
        data_type, nullable, default = token
        if data_type != "bigint":
            errors.append("invalid_type:provider_account_tokens.token_version")
        if nullable != "NO":
            errors.append("nullable:provider_account_tokens.token_version")
        default_value = (default or "").replace("::bigint", "").strip("() '")
        if default_value != "0":
            errors.append("invalid_default:provider_account_tokens.token_version")

    # Primary keys and uniqueness constraints are checked by exact ordered
    # attnums and canonical names, not merely by the presence of any constraint.
    for table, column_names, canonical_name in _REQUIRED_PRIMARY_KEYS:
        if table not in columns:
            continue
        cur.execute(
            """SELECT array_agg(attnum ORDER BY ord)::smallint[]
                 FROM unnest(%s::text[]) WITH ORDINALITY AS u(column_name,ord)
                 JOIN pg_attribute a ON a.attrelid=%s::regclass AND a.attname=u.column_name AND NOT a.attisdropped""",
            (list(column_names), table),
        )
        expected = cur.fetchone()[0]
        cur.execute("SELECT conname,conkey FROM pg_constraint WHERE conrelid=%s::regclass AND contype='p'", (table,))
        primary = cur.fetchall()
        if len(primary) != 1 or str(primary[0][0]) != canonical_name or list(primary[0][1] or []) != list(expected or []):
            errors.append(f"invalid_primary_key:{table}")

    for table, column_names, canonical_name in _REQUIRED_UNIQUES:
        if table not in columns:
            continue
        cur.execute(
            """SELECT array_agg(attnum ORDER BY ord)::smallint[]
                 FROM unnest(%s::text[]) WITH ORDINALITY AS u(column_name,ord)
                 JOIN pg_attribute a ON a.attrelid=%s::regclass AND a.attname=u.column_name AND NOT a.attisdropped""",
            (list(column_names), table),
        )
        expected = cur.fetchone()[0]
        cur.execute(
            """SELECT conname,conkey FROM pg_constraint
                WHERE conrelid=%s::regclass AND contype='u'
                  AND (conname=%s OR conkey=%s::smallint[])""",
            (table, canonical_name, list(expected or [])),
        )
        unique_rows = cur.fetchall()
        if len(unique_rows) != 1 or str(unique_rows[0][0]) != canonical_name or list(unique_rows[0][1] or []) != list(expected or []):
            errors.append(f"invalid_unique:{table}.{canonical_name}")
        cur.execute(
            """SELECT count(*) FROM pg_index i JOIN pg_class ci ON ci.oid=i.indexrelid
                WHERE i.indrelid=%s::regclass AND i.indisunique AND NOT i.indisprimary
                  AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid=i.indexrelid)
                  AND i.indkey::text=array_to_string(%s::smallint[],' ')""",
            (table, list(expected or [])),
        )
        if int(cur.fetchone()[0] or 0) != 0:
            errors.append(f"standalone_unique_duplicate:{table}.{canonical_name}")

    for required_column in ("user_id", "token_hash", "expires_at", "created_at"):
        definition = columns.get("admin_sessions", {}).get(required_column)
        if definition is not None and definition[1] != "NO":
            errors.append(f"nullable:admin_sessions.{required_column}")

    for child, child_column, parent, parent_column, delete_action, canonical_name in _REQUIRED_FOREIGN_KEYS:
        if child not in columns or parent not in columns:
            continue
        cur.execute(
            """SELECT c.conname,c.confdeltype::text,c.convalidated
                 FROM pg_constraint c
                WHERE c.conrelid=%s::regclass
                  AND c.confrelid=%s::regclass
                  AND c.contype='f'
                  AND c.conkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=%s::regclass AND attname=%s AND NOT attisdropped)]::smallint[]
                  AND c.confkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=%s::regclass AND attname=%s AND NOT attisdropped)]::smallint[]""",
            (child, parent, child, child_column, parent, parent_column),
        )
        fks = cur.fetchall()
        label = f"{child}.{child_column}->{parent}.{parent_column}"
        if len(fks) != 1:
            errors.append(f"foreign_key_count:{label}:{len(fks)}")
            continue
        name, actual_action, validated = fks[0]
        if canonical_name and str(name) != canonical_name:
            errors.append(f"foreign_key_name:{label}")
        if str(actual_action) != delete_action:
            errors.append(f"foreign_key_delete_action:{label}")
        if not bool(validated):
            errors.append(f"foreign_key_not_validated:{label}")

    for index_name in ("idx_provider_accounts_provider_email", "idx_media_tasks_idempotency"):
        cur.execute("SELECT to_regclass(%s)", (index_name,))
        if cur.fetchone()[0] is None:
            errors.append(f"missing_unique_index:{index_name}")

    # ── Vault V2 precise postconditions ───────────────────────────────────
    if "vault_key_versions" in columns and "vault_secrets" in columns:
        # Unique partial index: unique + exact predicate status=active + single status key
        cur.execute(
            """SELECT i.indisunique, pg_get_expr(i.indpred, i.indrelid), pg_get_expr(i.indexprs, i.indrelid),
                      i.indnkeyatts
                 FROM pg_index i
                 JOIN pg_class c ON c.oid=i.indexrelid
                WHERE i.indrelid='vault_key_versions'::regclass
                  AND c.relname='idx_vault_key_versions_one_active'"""
        )
        idx = cur.fetchone()
        if idx is None:
            errors.append("missing_unique_index:idx_vault_key_versions_one_active")
        else:
            indisunique, pred, expr, nkeys = idx
            if not indisunique:
                errors.append("invalid_unique_index:idx_vault_key_versions_one_active:not_unique")
            if int(nkeys or 0) != 1:
                errors.append("invalid_unique_index:idx_vault_key_versions_one_active:key_count")
            pred_s = (pred or "").lower().replace(" ", "")
            # Normalize common PG casts/noise
            pred_n = pred_s.replace("::text", "").replace("::character varying", "")
            pred_core = pred_n.replace("(", "").replace(")", "")
            pred_ok = pred_core == "status='active'"
            if (not pred_ok) or ("or" in pred_n) or ("decrypt_only" in pred_n) or ("in(" in pred_n):
                errors.append("invalid_unique_index:idx_vault_key_versions_one_active:predicate")
            expr_s = (expr or "").lower().replace(" ", "")
            cur.execute(
                """SELECT a.attname
                     FROM pg_index i
                     JOIN pg_class c ON c.oid=i.indexrelid
                     JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum = ANY(i.indkey)
                    WHERE c.relname='idx_vault_key_versions_one_active'"""
            )
            cols = [r[0] for r in cur.fetchall()]
            if not ((expr_s and "status" in expr_s) or cols == ["status"]):
                errors.append("invalid_unique_index:idx_vault_key_versions_one_active:expression")

        # Envelope CHECK: full canonical expression equality (shared fingerprint)
        if not _vault_envelope_check_is_canonical(cur):
            defn, validated = _read_vault_envelope_check(cur)
            if defn is None:
                errors.append("missing_check:vault_secrets_envelope_check")
            else:
                errors.append("invalid_check:vault_secrets_envelope_check")


        # Composite FK vault_secrets(kek_id,kek_version)->vault_key_versions exact
        cur.execute(
            """SELECT a_child.attname, a_parent.attname, c.confdeltype::text, c.convalidated, c.conname
                 FROM pg_constraint c
                 JOIN unnest(c.conkey) WITH ORDINALITY AS ck(attnum, ord) ON true
                 JOIN unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord) ON fk.ord=ck.ord
                 JOIN pg_attribute a_child ON a_child.attrelid=c.conrelid AND a_child.attnum=ck.attnum
                 JOIN pg_attribute a_parent ON a_parent.attrelid=c.confrelid AND a_parent.attnum=fk.attnum
                WHERE c.conrelid='vault_secrets'::regclass
                  AND c.confrelid='vault_key_versions'::regclass
                  AND c.contype='f'
                ORDER BY ck.ord"""
        )
        fk_rows = cur.fetchall()
        if len(fk_rows) != 2:
            errors.append(f"foreign_key_count:vault_secrets.kek->vault_key_versions:{len(fk_rows)}")
        else:
            child_cols = [r[0] for r in fk_rows]
            parent_cols = [r[1] for r in fk_rows]
            deltype = fk_rows[0][2]
            validated = fk_rows[0][3]
            conname = fk_rows[0][4]
            if child_cols != ["kek_id", "kek_version"] or parent_cols != ["kek_id", "kek_version"]:
                errors.append("foreign_key_columns:vault_secrets.kek->vault_key_versions")
            if str(deltype) != "r":  # restrict
                errors.append("foreign_key_delete_action:vault_secrets.kek->vault_key_versions")
            if not validated:
                errors.append("foreign_key_not_validated:vault_secrets.kek->vault_key_versions")
            if conname != "fk_vault_secrets_kek":
                errors.append("foreign_key_name:vault_secrets.kek->vault_key_versions")

    return errors


def database_url() -> str:
    try:
        import grok2api.config as _cfg

        u = (getattr(_cfg, "DATABASE_URL", None) or "").strip()
        if u:
            return u
    except Exception:
        pass
    return (DATABASE_URL or "").strip()


def pg_enabled() -> bool:
    if not database_url():
        return False
    try:
        get_pool()
        return _pool is not None
    except Exception:
        return False


def get_pool():
    global _pool, _import_error, _schema_ready
    if not database_url():
        return None
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        try:
            from psycopg_pool import ConnectionPool  # type: ignore
        except ImportError as e:
            _import_error = (
                "psycopg not installed; pip install -r requirements-store.txt"
            )
            raise RuntimeError(_import_error) from e
        # Scale pool with process workers; cap to protect Postgres.
        try:
            import grok2api.config as _cfg
            workers = max(1, int(getattr(_cfg, "WORKERS", 2) or 2))
        except Exception:
            workers = 2
        max_size = max(4, min(32, workers * 3))
        min_size = 1 if workers <= 2 else 2
        candidate = ConnectionPool(
            conninfo=database_url(),
            min_size=min_size,
            max_size=max_size,
            kwargs={"autocommit": False},
            open=True,
        )
        try:
            _ensure_schema(candidate)
        except Exception:
            try:
                candidate.close()
            finally:
                _pool = None
                _schema_ready = False
            raise
        _pool = candidate
        return _pool


def _ensure_schema(pool) -> None:
    global _schema_ready
    if _schema_ready:
        return
    required_failures: list[str] = []
    best_effort_failures: list[str] = []
    postcondition_errors: list[str] = []
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            for index, stmt in enumerate(_SCHEMA_MIGRATIONS):
                # PostgreSQL marks the transaction aborted after one DDL error.
                # A SAVEPOINT lets later forward fixes run, but required failures
                # are still reported and fail readiness after successful fixes
                # have been committed for the next startup attempt.
                savepoint = f"g2a_schema_{index}"
                name = _migration_name(index, stmt)
                required = _migration_required(stmt)
                try:
                    cur.execute(f"SAVEPOINT {savepoint}")
                    cur.execute(stmt)
                    cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                except Exception as exc:
                    try:
                        cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                    except Exception:
                        raise
                    diagnostic = f"{name}:{_migration_error(exc)}"
                    if required:
                        required_failures.append(diagnostic)
                        log.error("required schema migration failed: %s", diagnostic)
                    else:
                        best_effort_failures.append(diagnostic)
                        log.warning("best-effort schema migration failed: %s", diagnostic)
            # Shared Vault envelope CHECK reconcile (same fingerprint as postcondition)
            try:
                cur.execute("SELECT to_regclass('vault_secrets')")
                if cur.fetchone()[0] is not None:
                    cur.execute("SAVEPOINT g2a_vault_envelope")
                    try:
                        _reconcile_vault_envelope_check(cur)
                        cur.execute("RELEASE SAVEPOINT g2a_vault_envelope")
                    except Exception as env_exc:
                        cur.execute("ROLLBACK TO SAVEPOINT g2a_vault_envelope")
                        cur.execute("RELEASE SAVEPOINT g2a_vault_envelope")
                        required_failures.append(
                            f"vault_secrets_envelope_check:{_migration_error(env_exc)}"
                        )
                        log.error("required vault envelope check reconcile failed: %s", env_exc)
            except Exception as env_outer:
                required_failures.append(
                    f"vault_secrets_envelope_check:{_migration_error(env_outer)}"
                )
            postcondition_errors = _schema_postcondition_errors(cur)
        # Preserve successful forward fixes even when another required item
        # failed. Startup remains failed and the next attempt retries everything.
        conn.commit()

    if required_failures or postcondition_errors:
        parts: list[str] = []
        if required_failures:
            parts.append("required=" + ",".join(required_failures))
        if postcondition_errors:
            parts.append("postconditions=" + ",".join(postcondition_errors))
        raise RuntimeError("PostgreSQL schema migration incomplete: " + "; ".join(parts))
    if best_effort_failures:
        log.warning("PostgreSQL schema ready with %d best-effort index failure(s)", len(best_effort_failures))
    _schema_ready = True


@contextmanager
def connection() -> Iterator[Any]:
    pool = get_pool()
    if pool is None:
        raise RuntimeError("PostgreSQL not configured")
    with pool.connection() as conn:
        yield conn


def ping(*, force: bool = False) -> bool:
    try:
        if not database_url():
            return False
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return True
    except Exception:
        return False


def import_error() -> str | None:
    return _import_error


def _ts(value: Any) -> Any:
    """Convert unix float / ISO string to datetime-friendly value for psycopg."""
    if value is None or value == "":
        return None
    if hasattr(value, "timestamp"):
        return value
    try:
        from datetime import datetime, timezone

        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        s = str(value).strip()
        if not s:
            return None
        # allow ISO
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _unix(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if hasattr(value, "timestamp"):
            return float(value.timestamp())
        return float(value)
    except Exception:
        return None


def json_dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
