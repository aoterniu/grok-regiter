#!/usr/bin/env bash
# Isolated Vault V2 integration gate — temp PG + temp keyring only.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ID="omnibridge-vaultv2-test-$RANDOM-$$"
PG="$ID-pg"; NET="$ID-net"
PG_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
VAULT_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
IMAGE="grokcli-2api:local-argon2"
KEYRING="$(mktemp)"
cleanup(){
  docker rm -f "$PG" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -f "$KEYRING"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -t "$IMAGE" -f - "$ROOT" <<'DOCKERFILE'
FROM grokcli-2api:local
RUN pip install --no-cache-dir 'argon2-cffi>=23.1.0'
DOCKERFILE
fi

# Generate temp keyring (32-byte KEK)
python3 - "$KEYRING" <<'PY'
import base64, json, secrets, sys
path = sys.argv[1]
mat = secrets.token_bytes(32)
json.dump({"keys":[{"id":"local","version":1,"material_b64":base64.b64encode(mat).decode()}]}, open(path,"w"))
print("keyring ready")
PY

docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" \
  -e POSTGRES_USER=test -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=test \
  postgres:16-alpine >/dev/null
for _ in $(seq 1 30); do docker exec "$PG" pg_isready -U test -d test >/dev/null 2>&1 && break; sleep 1; done
docker exec "$PG" pg_isready -U test -d test >/dev/null

run_py() {
  local code="$1"
  docker run --rm --network "$NET" \
    -v "$ROOT:/workspace:ro" \
    -v "$KEYRING:/tmp/keyring.json:ro" \
    -w /workspace \
    -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
    -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
    -e REDIS_URL='' -e GROK2API_REDIS_URL='' \
    -e GROK2API_CREDENTIAL_MASTER_KEY="$VAULT_KEY" \
    -e FEATURE_VAULT_V2=1 \
    -e OMNIBRIDGE_VAULT_V2=1 \
    -e OMNIBRIDGE_VAULT_KEYRING_FILE=/tmp/keyring.json \
    -e OMNIBRIDGE_VAULT_ACTIVE_KEK_ID=local \
    -e OMNIBRIDGE_VAULT_ACTIVE_KEK_VERSION=1 \
    -e OMNIBRIDGE_VAULT_V2_INTEGRATION=1 \
    --entrypoint python "$IMAGE" -c "$code"
}

# migrations
run_py 'import sys; sys.path.insert(0,"/workspace"); from grok2api.store.pg import get_pool; get_pool(); print("migration ok")'
run_py 'import sys; sys.path.insert(0,"/workspace"); from grok2api.store.pg import get_pool; get_pool(); print("migration ok")'

# PG integration
run_py '
import sys
sys.path.insert(0, "/workspace")
import unittest
from tests.vault_v2_pg_integration import VaultV2PgIntegration
result = unittest.TextTestRunner(verbosity=2).run(unittest.TestLoader().loadTestsFromTestCase(VaultV2PgIntegration))
raise SystemExit(0 if result.wasSuccessful() else 1)
'

# HTTP e2e
run_py '
import sys
sys.path.insert(0, "/workspace")
import unittest
from tests.test_vault_v2_http_e2e import VaultV2HttpE2E
result = unittest.TextTestRunner(verbosity=2).run(unittest.TestLoader().loadTestsFromTestCase(VaultV2HttpE2E))
raise SystemExit(0 if result.wasSuccessful() else 1)
'

echo "vault v2 integration: PASS ($ID cleaned on exit)"
