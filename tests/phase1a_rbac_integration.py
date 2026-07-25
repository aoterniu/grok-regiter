"""Phase 1A RBAC/audit integration checks for an isolated PostgreSQL DB."""
from __future__ import annotations

import os
import unittest

if os.getenv("OMNIBRIDGE_PHASE1A_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_PHASE1A_INTEGRATION=1")

from grok2api.domain import rbac_repository
from grok2api.store.pg import connection, get_pool

PREFIX = "phase1a-"


def execute(sql: str, params: tuple = ()) -> None:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()


def one(sql: str, params: tuple = ()):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()


class Phase1aRbacIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        get_pool()

    def setUp(self) -> None:
        execute("DELETE FROM audit_events WHERE action LIKE %s", (PREFIX + "%",))
        execute("DELETE FROM project_members WHERE user_id LIKE %s", (PREFIX + "%",))
        execute("DELETE FROM projects WHERE id LIKE %s", (PREFIX + "%",))
        execute("DELETE FROM users WHERE id LIKE %s", (PREFIX + "%",))

    def tearDown(self) -> None:
        self.setUp()

    def add_user(self, suffix: str, role: str = "admin", status: str = "active", must_change: bool = False) -> str:
        user_id = PREFIX + suffix
        execute(
            "INSERT INTO users(id,username,password_hash,role,status,must_change_password) VALUES (%s,%s,%s,%s,%s,%s)",
            (user_id, user_id, "test-hash", role, status, must_change),
        )
        return user_id

    def test_seed_is_idempotent_and_uses_actual_nondefault_ids(self) -> None:
        rows = one("SELECT count(*),count(DISTINCT name) FROM roles WHERE name IN ('super_admin','admin','operator','viewer')")
        self.assertEqual(rows, (4, 4))
        self.assertEqual(one("SELECT id FROM roles WHERE name='admin'"), ("custom-role-admin",))
        self.assertEqual(one("SELECT id FROM permissions WHERE name='accounts.read'"), ("custom-perm-accounts-read",))
        mapped = one(
            """SELECT count(*) FROM role_permissions rp
                 JOIN roles r ON r.id=rp.role_id JOIN permissions p ON p.id=rp.permission_id
                WHERE r.name='admin' AND p.name='accounts.read'"""
        )
        self.assertEqual(mapped, (1,))
        super_counts = one(
            """SELECT
                 (SELECT count(*) FROM role_permissions rp JOIN roles r ON r.id=rp.role_id WHERE r.name='super_admin'),
                 (SELECT count(*) FROM permissions)"""
        )
        self.assertEqual(super_counts[0], super_counts[1])

    def test_database_mapping_changes_take_effect_immediately(self) -> None:
        user_id = self.add_user("authority", role="admin")
        self.assertTrue(rbac_repository.check(user_id, "accounts.read"))
        execute(
            """DELETE FROM role_permissions rp USING roles r,permissions p
                WHERE rp.role_id=r.id AND rp.permission_id=p.id
                  AND r.name='admin' AND p.name='accounts.read'"""
        )
        self.assertFalse(rbac_repository.check(user_id, "accounts.read"))
        execute(
            """INSERT INTO role_permissions(role_id,permission_id)
                 SELECT r.id,p.id FROM roles r CROSS JOIN permissions p
                  WHERE r.name='admin' AND p.name='accounts.read'
                 ON CONFLICT DO NOTHING"""
        )
        self.assertTrue(rbac_repository.check(user_id, "accounts.read"))

    def test_project_scope_status_and_forced_password_change(self) -> None:
        user_id = self.add_user("project", role="admin")
        execute("INSERT INTO projects(id,name) VALUES (%s,%s),(%s,%s)", (PREFIX + "p1", "p1", PREFIX + "p2", "p2"))
        execute(
            "INSERT INTO project_members(project_id,user_id,role) VALUES (%s,%s,'viewer')",
            (PREFIX + "p1", user_id),
        )
        self.assertTrue(rbac_repository.check(user_id, "accounts.write"))
        self.assertTrue(rbac_repository.check(user_id, "accounts.read", PREFIX + "p1"))
        self.assertFalse(rbac_repository.check(user_id, "accounts.write", PREFIX + "p1"))
        self.assertFalse(rbac_repository.check(user_id, "accounts.read", PREFIX + "p2"))
        execute("UPDATE project_members SET role='unknown-role' WHERE project_id=%s AND user_id=%s", (PREFIX + "p1", user_id))
        self.assertFalse(rbac_repository.check(user_id, "accounts.read", PREFIX + "p1"))

        execute("UPDATE users SET status='locked' WHERE id=%s", (user_id,))
        self.assertFalse(rbac_repository.check(user_id, "accounts.read"))
        execute("UPDATE users SET status='inactive' WHERE id=%s", (user_id,))
        self.assertFalse(rbac_repository.check(user_id, "accounts.read"))
        execute("DELETE FROM users WHERE id=%s", (user_id,))
        self.assertFalse(rbac_repository.check(user_id, "accounts.read"))

        forced = self.add_user("forced", role="admin", must_change=True)
        self.assertTrue(rbac_repository.check(forced, "auth.session"))
        self.assertTrue(rbac_repository.check(forced, "auth.change_password"))
        self.assertTrue(rbac_repository.check(forced, "auth.logout"))
        self.assertFalse(rbac_repository.check(forced, "accounts.read"))

    def test_audit_redacts_json_and_survives_actor_deletion(self) -> None:
        actor = self.add_user("auditor", role="admin")
        raw_secret = "phase1a-raw-secret-must-not-survive"
        rbac_repository.audit(
            actor,
            PREFIX + "write",
            target_type="account",
            target_id="target-1",
            project_id="project-audit",
            ok=False,
            detail={
                "message": "kept",
                "nested": {"password": raw_secret, "token": raw_secret},
                "items": [{"api_key": raw_secret}, {"safe": "value"}],
            },
            ip="i" * 100,
            user_agent="u" * 400,
        )
        row = one(
            "SELECT actor_user_id,action,target_type,target_id,project_id,ok,detail::text,length(ip),length(user_agent) FROM audit_events WHERE action=%s",
            (PREFIX + "write",),
        )
        self.assertEqual(row[:6], (actor, PREFIX + "write", "account", "target-1", "project-audit", False))
        self.assertIn("kept", row[6])
        self.assertIn("value", row[6])
        self.assertNotIn(raw_secret, row[6])
        self.assertEqual(row[7:], (80, 300))
        execute("DELETE FROM users WHERE id=%s", (actor,))
        self.assertEqual(one("SELECT count(*) FROM audit_events WHERE action=%s", (PREFIX + "write",)), (1,))

    def test_legacy_api_key_fields_are_preserved(self) -> None:
        row = one(
            "SELECT name,prefix,key_hash,secret,enabled,note,request_count,project_id FROM api_keys WHERE id='legacy-preserved-key'"
        )
        self.assertEqual(row, ("legacy", "legacy-prefix", "legacy-hash", "legacy-secret-placeholder", False, "legacy-note", 17, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
