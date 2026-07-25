#!/usr/bin/env bash
# Isolated Phase 0 PostgreSQL migration gate. Never uses compose resources.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ID="omnibridge-phase0-test-$RANDOM-$$"; PG="$ID-pg"; REDIS="$ID-redis"; NET="$ID-net"
PG_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
VAULT_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
cleanup(){ docker rm -f "$PG" "$REDIS" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" -e POSTGRES_USER=test -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=test postgres:16-alpine >/dev/null
docker run -d --name "$REDIS" --network "$NET" redis:7-alpine >/dev/null
for _ in $(seq 1 30); do docker exec "$PG" pg_isready -U test -d test >/dev/null 2>&1 && break; sleep 1; done
docker exec "$PG" pg_isready -U test -d test >/dev/null
for _ in $(seq 1 30); do docker exec "$REDIS" redis-cli ping 2>/dev/null | grep -q PONG && break; sleep 1; done
docker exec "$REDIS" redis-cli ping | grep -q PONG
run_migration(){ docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" -e REDIS_URL='' -e GROK2API_REDIS_URL='' --entrypoint python grokcli-2api:local -c 'from grok2api.store.pg import get_pool; get_pool()'; }
# Upgrade an old token table row without token_version, then execute migrations twice in fresh processes.
docker exec -i "$PG" psql -U test -d test >/dev/null <<'SQL'
CREATE TABLE provider_accounts (
  id TEXT PRIMARY KEY, provider TEXT NOT NULL, account_type TEXT NOT NULL DEFAULT 'oauth',
  email TEXT, account_id TEXT, plan_type TEXT, status TEXT NOT NULL DEFAULT 'active',
  enabled BOOLEAN NOT NULL DEFAULT true, group_id TEXT, proxy_binding TEXT,
  tags JSONB NOT NULL DEFAULT '[]', quota_snapshot JSONB NOT NULL DEFAULT '{}',
  usage_count BIGINT NOT NULL DEFAULT 0, last_refresh_at TIMESTAMPTZ,
  last_probe_at TIMESTAMPTZ, last_error TEXT, cooldown_until TIMESTAMPTZ,
  metadata JSONB NOT NULL DEFAULT '{}', created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE provider_account_tokens (account_id TEXT PRIMARY KEY REFERENCES provider_accounts(id), access_ciphertext TEXT, refresh_ciphertext TEXT, expires_at TIMESTAMPTZ, key_id TEXT NOT NULL, key_version INT NOT NULL DEFAULT 1, updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO provider_accounts(id,provider) VALUES ('legacy','openai');
INSERT INTO provider_account_tokens(account_id,access_ciphertext,key_id) VALUES ('legacy','ciphertext','old');
SQL
run_migration; run_migration
docker exec "$PG" psql -U test -d test -Atc "SELECT data_type||':'||is_nullable||':'||replace(coalesce(column_default,''),'::bigint','') FROM information_schema.columns WHERE table_name='provider_account_tokens' AND column_name='token_version'" | grep -q '^bigint:NO:0$'
docker exec "$PG" psql -U test -d test -Atc "SELECT token_version||':'||access_ciphertext FROM provider_account_tokens WHERE account_id='legacy'" | grep -q '^0:ciphertext$'

# A required migration failure must leave schema readiness false and make the
# process fail. This uses static DDL only and never reads application row data.
set +e
docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL='' -e GROK2API_REDIS_URL='' --entrypoint python grokcli-2api:local -c '
import sys
import grok2api.store.pg as pg
pg._SCHEMA_MIGRATIONS = (*pg._SCHEMA_MIGRATIONS, "ALTER TABLE omnibridge_required_missing ADD COLUMN IF NOT EXISTS value TEXT")
try:
    pg.get_pool()
except RuntimeError as exc:
    assert "required=" in str(exc)
    assert pg._schema_ready is False
    sys.exit(23)
raise AssertionError("required migration failure was silently accepted")
' >/dev/null 2>&1
required_failure_status=$?
set -e
if [[ "$required_failure_status" -ne 23 ]]; then
  echo "required migration failure gate did not fail closed (status=$required_failure_status)" >&2
  exit 1
fi

# Repository concurrency and fencing checks run only against this isolated DB.
docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL='' -e GROK2API_REDIS_URL='' \
  -e GROK2API_CREDENTIAL_MASTER_KEY="$VAULT_KEY" \
  -e OMNIBRIDGE_PHASE0_INTEGRATION=1 -e PYTHONPATH=/workspace \
  --entrypoint python grokcli-2api:local tests/phase0_pg_integration.py

docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL="redis://$REDIS:6379/15" -e GROK2API_REDIS_URL="redis://$REDIS:6379/15" \
  -e GROK2API_CREDENTIAL_MASTER_KEY="$VAULT_KEY" \
  -e OMNIBRIDGE_PHASE0_INTEGRATION=1 -e PYTHONPATH=/workspace \
  --entrypoint python grokcli-2api:local tests/phase0_redis_integration.py

echo "phase0 postgres/redis migration/cooldown/CAS/lock integration: PASS ($ID cleaned on exit)"
