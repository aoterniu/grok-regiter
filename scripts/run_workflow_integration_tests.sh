#!/usr/bin/env bash
# Isolated Persistent Workflow gate — temp PG + temp Redis only.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ID="omnibridge-workflow-test-$RANDOM-$$"
PG="$ID-pg"; REDIS="$ID-redis"; NET="$ID-net"
PG_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
cleanup(){
  docker rm -f "$PG" "$REDIS" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" \
  -e POSTGRES_USER=test -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=test \
  postgres:16-alpine >/dev/null
docker run -d --name "$REDIS" --network "$NET" redis:7-alpine >/dev/null
for _ in $(seq 1 30); do docker exec "$PG" pg_isready -U test -d test >/dev/null 2>&1 && break; sleep 1; done
docker exec "$PG" pg_isready -U test -d test >/dev/null
for _ in $(seq 1 30); do docker exec "$REDIS" redis-cli ping 2>/dev/null | grep -q PONG && break; sleep 1; done
docker exec "$REDIS" redis-cli ping | grep -q PONG

docker run --rm --network "$NET" \
  -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL="redis://$REDIS:6379/14" \
  -e GROK2API_REDIS_URL="redis://$REDIS:6379/14" \
  -e FEATURE_WORKFLOW=1 \
  -e OMNIBRIDGE_WORKFLOW=1 \
  -e OMNIBRIDGE_WORKFLOW_INTEGRATION=1 \
  -e PYTHONPATH=/workspace \
  --entrypoint python grokcli-2api:local -m unittest \
  tests.workflow_pg_redis_integration \
  tests.workflow_crash_recovery_integration \
  tests.workflow_secret_contract_integration \
  tests.workflow_delivery_integration \
  tests.test_workflow_http_e2e \
  tests.workflow_tenant_integration \
  tests.workflow_acceptance_integration -v

echo "workflow integration: PASS ($ID cleaned on exit)"
