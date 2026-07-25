#!/usr/bin/env bash
# Isolated Phase 1A canonical-FK and deletion-policy integration gate.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ID="omnibridge-phase1a-test-$RANDOM-$$"; PG="$ID-pg"; NET="$ID-net"
PG_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
cleanup(){ docker rm -f "$PG" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" \
  -e POSTGRES_USER=test -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=test \
  postgres:16-alpine >/dev/null
for _ in $(seq 1 30); do docker exec "$PG" pg_isready -U test -d test >/dev/null 2>&1 && break; sleep 1; done
docker exec "$PG" pg_isready -U test -d test >/dev/null

# Simulate an early/partial RBAC schema with wrong actions, wrong names and one
# duplicate FK. The canonical reconcile migration must replace all of them.
docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U test -d test >/dev/null <<'SQL'
CREATE TABLE users (
  id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'viewer', must_change_password BOOLEAN NOT NULL DEFAULT false,
  status TEXT NOT NULL DEFAULT 'active', created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE projects (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_user_id TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(owner_user_id,name),
  CONSTRAINT fk_projects_owner FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE NO ACTION
);
CREATE TABLE project_members (
  project_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
  PRIMARY KEY(project_id,user_id),
  CONSTRAINT old_members_project FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE NO ACTION,
  CONSTRAINT duplicate_members_project FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
  CONSTRAINT old_members_user FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE NO ACTION
);
CREATE TABLE roles (id TEXT NOT NULL UNIQUE, name TEXT PRIMARY KEY);
CREATE TABLE permissions (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE role_permissions (
  role_id TEXT NOT NULL, permission_id TEXT NOT NULL, PRIMARY KEY(role_id,permission_id),
  CONSTRAINT old_role_permission_role FOREIGN KEY(role_id) REFERENCES roles(id) ON DELETE NO ACTION,
  CONSTRAINT old_role_permission_permission FOREIGN KEY(permission_id) REFERENCES permissions(id) ON DELETE NO ACTION
);
CREATE TABLE admin_sessions (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
  expires_at TIMESTAMPTZ NOT NULL, revoked_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT old_admin_session_user FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE NO ACTION
);
CREATE TABLE api_keys (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, prefix TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
  secret TEXT, enabled BOOLEAN NOT NULL DEFAULT true, note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), last_used_at TIMESTAMPTZ,
  request_count BIGINT NOT NULL DEFAULT 0, project_id TEXT,
  CONSTRAINT old_api_key_project FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE NO ACTION
);
CREATE UNIQUE INDEX duplicate_users_username ON users(username);
INSERT INTO roles(id,name) VALUES
 ('custom-role-super','super_admin'),('custom-role-admin','admin'),
 ('custom-role-operator','operator'),('custom-role-viewer','viewer');
INSERT INTO permissions(id,name) VALUES ('custom-perm-accounts-read','accounts.read');
INSERT INTO api_keys(id,name,prefix,key_hash,secret,enabled,note,request_count)
 VALUES ('legacy-preserved-key','legacy','legacy-prefix','legacy-hash','legacy-secret-placeholder',false,'legacy-note',17);
SQL

run_migration(){
  local db="${1:-test}"
  docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
    -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/$db" \
    -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/$db" \
    -e REDIS_URL='' -e GROK2API_REDIS_URL='' --entrypoint python grokcli-2api:local \
    -c 'from grok2api.store.pg import get_pool; get_pool()'
}
run_migration test
run_migration test

# Canonical names/actions and duplicate removal are also checked by schema
# postconditions; these direct assertions make failures easy to diagnose.
docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U test -d test >/dev/null <<'SQL'
DO $$
DECLARE item RECORD; n INT;
BEGIN
  FOR item IN SELECT * FROM (VALUES
    ('projects','fk_projects_owner','n'),
    ('project_members','fk_members_project','c'),
    ('project_members','fk_members_user','c'),
    ('role_permissions','fk_role_permissions_role','c'),
    ('role_permissions','fk_role_permissions_permission','c'),
    ('admin_sessions','fk_admin_sessions_user','c'),
    ('api_keys','fk_api_keys_project','n')
  ) AS v(table_name,constraint_name,delete_action)
  LOOP
    SELECT count(*) INTO n FROM pg_constraint
     WHERE conrelid=to_regclass(item.table_name) AND contype='f'
       AND conname=item.constraint_name AND confdeltype::text=item.delete_action
       AND convalidated;
    IF n <> 1 THEN RAISE EXCEPTION 'canonical FK invalid: %', item.constraint_name; END IF;
  END LOOP;
END $$;

INSERT INTO users(id,username,password_hash,role) VALUES
 ('owner','owner','test-hash','admin'),
 ('member','member','test-hash','operator'),
 ('project-member','project-member','test-hash','viewer');
INSERT INTO projects(id,name,owner_user_id) VALUES ('p1','one','owner'),('p2','two',NULL);
INSERT INTO project_members(project_id,user_id,role) VALUES ('p1','member','operator'),('p2','project-member','viewer');
INSERT INTO admin_sessions(id,user_id,token_hash,expires_at) VALUES ('s1','member','test-token-hash',now()+interval '1 hour');
INSERT INTO api_keys(id,name,prefix,key_hash,project_id) VALUES ('k1','key','prefix','test-key-hash','p1');
INSERT INTO roles(id,name) VALUES ('r1','test-role'),('r2','test-role-2');
INSERT INTO permissions(id,name) VALUES ('perm1','test.permission'),('perm2','test.permission.2');
INSERT INTO role_permissions(role_id,permission_id) VALUES ('r1','perm1'),('r2','perm2');

DELETE FROM users WHERE id='owner';
DO $$ BEGIN IF (SELECT owner_user_id FROM projects WHERE id='p1') IS NOT NULL THEN RAISE EXCEPTION 'owner SET NULL failed'; END IF; END $$;
DELETE FROM users WHERE id='member';
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM project_members WHERE user_id='member') THEN RAISE EXCEPTION 'member CASCADE failed'; END IF;
 IF EXISTS(SELECT 1 FROM admin_sessions WHERE user_id='member') THEN RAISE EXCEPTION 'session CASCADE failed'; END IF;
END $$;
DELETE FROM projects WHERE id='p2';
DO $$ BEGIN IF EXISTS(SELECT 1 FROM project_members WHERE project_id='p2') THEN RAISE EXCEPTION 'project member CASCADE failed'; END IF; END $$;
DELETE FROM projects WHERE id='p1';
DO $$ BEGIN IF (SELECT project_id FROM api_keys WHERE id='k1') IS NOT NULL THEN RAISE EXCEPTION 'api key SET NULL failed'; END IF; END $$;
DELETE FROM roles WHERE id='r1';
DELETE FROM permissions WHERE id='perm2';
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM role_permissions WHERE role_id='r1') THEN RAISE EXCEPTION 'role permission role CASCADE failed'; END IF;
 IF EXISTS(SELECT 1 FROM role_permissions WHERE permission_id='perm2') THEN RAISE EXCEPTION 'role permission permission CASCADE failed'; END IF;
END $$;
SQL

# Empty partial admin_sessions upgrades without inventing rows.
docker exec "$PG" createdb -U test partial_empty
docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U test -d partial_empty >/dev/null <<'SQL'
CREATE TABLE admin_sessions (id TEXT PRIMARY KEY);
SQL
run_migration partial_empty
run_migration partial_empty
docker exec "$PG" psql -U test -d partial_empty -Atc "SELECT count(*) FROM admin_sessions" | grep -q '^0$'
docker exec "$PG" psql -U test -d partial_empty -Atc "SELECT count(*) FROM information_schema.columns WHERE table_name='admin_sessions' AND column_name IN ('user_id','token_hash','expires_at','created_at') AND is_nullable='NO'" | grep -q '^4$'

# Existing rows with unknown ownership/token/expiry must fail closed.
docker exec "$PG" createdb -U test partial_invalid
docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U test -d partial_invalid >/dev/null <<'SQL'
CREATE TABLE admin_sessions (id TEXT PRIMARY KEY);
INSERT INTO admin_sessions(id) VALUES ('unrepairable-row');
SQL
set +e
run_migration partial_invalid >/dev/null 2>&1
partial_invalid_status=$?
set -e
if [[ "$partial_invalid_status" -eq 0 ]]; then
  echo "partial admin_sessions with unknown values was silently accepted" >&2
  exit 1
fi

# Duplicate PK and UNIQUE business data must fail rather than being deleted.
docker exec "$PG" createdb -U test duplicate_pk
docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U test -d duplicate_pk >/dev/null <<'SQL'
CREATE TABLE users (id TEXT NOT NULL,username TEXT NOT NULL,password_hash TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'viewer',must_change_password BOOLEAN NOT NULL DEFAULT false,status TEXT NOT NULL DEFAULT 'active',created_at TIMESTAMPTZ NOT NULL DEFAULT now(),updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO users(id,username,password_hash) VALUES ('duplicate','one','x'),('duplicate','two','x');
SQL
set +e
run_migration duplicate_pk >/dev/null 2>&1
duplicate_pk_status=$?
set -e
if [[ "$duplicate_pk_status" -eq 0 ]]; then
  echo "duplicate PK data was silently accepted" >&2
  exit 1
fi

docker exec "$PG" createdb -U test duplicate_unique
docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U test -d duplicate_unique >/dev/null <<'SQL'
CREATE TABLE users (id TEXT PRIMARY KEY,username TEXT NOT NULL,password_hash TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'viewer',must_change_password BOOLEAN NOT NULL DEFAULT false,status TEXT NOT NULL DEFAULT 'active',created_at TIMESTAMPTZ NOT NULL DEFAULT now(),updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO users(id,username,password_hash) VALUES ('one','duplicate-name','x'),('two','duplicate-name','x');
SQL
set +e
run_migration duplicate_unique >/dev/null 2>&1
duplicate_unique_status=$?
set -e
if [[ "$duplicate_unique_status" -eq 0 ]]; then
  echo "duplicate UNIQUE data was silently accepted" >&2
  exit 1
fi

docker run --rm --network "$NET" -v "$ROOT:/workspace:ro" -w /workspace \
  -e DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e GROK2API_DATABASE_URL="postgresql://test:$PG_PASSWORD@$PG:5432/test" \
  -e REDIS_URL='' -e GROK2API_REDIS_URL='' -e FEATURE_MULTI_TENANT=1 \
  -e OMNIBRIDGE_PHASE1A_INTEGRATION=1 -e PYTHONPATH=/workspace \
  --entrypoint python grokcli-2api:local tests/phase1a_rbac_integration.py

echo "phase1a canonical PK/UNIQUE/FK/RBAC/audit integration: PASS ($ID cleaned on exit)"
