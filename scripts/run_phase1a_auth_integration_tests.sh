#!/usr/bin/env bash
# Isolated Phase 1.1 auth integration gate — bootstrap, login, session, RBAC, HTTP E2E.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ID="omnibridge-phase1a-auth-test-$RANDOM-$$"; PG="$ID-pg"; NET="$ID-net"
PG_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
VAULT_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
IMAGE="grokcli-2api:local-argon2"
cleanup(){ docker rm -f "$PG" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Ensure temporary Argon2 image exists
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -t "$IMAGE" -f - "$ROOT" <<'DOCKERFILE'
FROM grokcli-2api:local
RUN pip install --no-cache-dir 'argon2-cffi>=23.1.0'
DOCKERFILE
fi

# Preflight: temporary image must produce $argon2id$ hashes
docker run --rm -v "$ROOT:/workspace:ro" -w /workspace --entrypoint python "$IMAGE" -c '
import sys
sys.path.insert(0, "/workspace")
import argon2
from grok2api.security.password import hash_password, argon2_available
assert argon2_available, "argon2 must be available in test image"
h = hash_password("preflight-password")
assert h.startswith("$argon2id$"), h[:40]
print("argon2 preflight: PASS")
'

docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" \
  -e POSTGRES_USER=test -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=test \
  postgres:16-alpine >/dev/null
for _ in $(seq 1 30); do docker exec "$PG" pg_isready -U test -d test >/dev/null 2>&1 && break; sleep 1; done
docker exec "$PG" pg_isready -U test -d test >/dev/null

# Run migrations twice (idempotent check)
run_migration(){
  docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
    -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
    -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
    -e REDIS_URL='' -e GROK2API_REDIS_URL='' \
    -e GROK2API_CREDENTIAL_MASTER_KEY="$VAULT_KEY" \
    --entrypoint python "$IMAGE" \
    -c '
import sys
sys.path.insert(0, "/workspace")
from grok2api.store.pg import get_pool
get_pool()
print("migration ok")
'
}
run_migration
run_migration

# DB-level auth integration tests — exit non-zero on failure
docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL='' -e GROK2API_REDIS_URL='' \
  -e GROK2API_CREDENTIAL_MASTER_KEY="$VAULT_KEY" \
  -e FEATURE_MULTI_TENANT=1 \
  -e OMNIBRIDGE_PHASE1A_INTEGRATION=1 \
  --entrypoint python "$IMAGE" -c '
import sys
sys.path.insert(0, "/workspace")
import unittest
from tests.phase1a_auth_integration import Phase1aAuthIntegration
suite = unittest.TestLoader().loadTestsFromTestCase(Phase1aAuthIntegration)
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
'

# HTTP E2E + CSRF + concurrent super_admin tests — exit non-zero on failure
docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL='' -e GROK2API_REDIS_URL='' \
  -e GROK2API_CREDENTIAL_MASTER_KEY="$VAULT_KEY" \
  -e FEATURE_MULTI_TENANT=1 \
  -e OMNIBRIDGE_PHASE1A_INTEGRATION=1 \
  --entrypoint python "$IMAGE" -c '
import sys
sys.path.insert(0, "/workspace")
import unittest
from tests.phase1a_http_e2e import Phase1aHttpE2ETest
suite = unittest.TestLoader().loadTestsFromTestCase(Phase1aHttpE2ETest)
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
'

echo "phase1a auth integration: PASS ($ID cleaned on exit)"
