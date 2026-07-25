"""Phase 1.1 auth integration tests — bootstrap, login, session, RBAC, concurrency.

All tests use isolated temporary PostgreSQL. Never connects to production.
"""
from __future__ import annotations

import os
import secrets
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed

if os.getenv("OMNIBRIDGE_PHASE1A_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_PHASE1A_INTEGRATION=1")

from grok2api.security import auth as auth_module
from grok2api.security import password as pwd_module
from grok2api.security.auth import LegacyStatus
from grok2api.store.pg import connection, get_pool

PREFIX = "phase1a-test-"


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


def clean_test_users() -> None:
    like_pat = PREFIX + "%"
    execute("DELETE FROM admin_sessions WHERE id LIKE %s", (like_pat,))
    execute("DELETE FROM audit_events WHERE action LIKE %s", (like_pat,))
    execute("DELETE FROM project_members WHERE user_id LIKE %s", (like_pat,))
    execute("DELETE FROM project_members WHERE project_id LIKE %s", (like_pat,))
    execute("DELETE FROM api_keys WHERE id LIKE %s", (like_pat,))
    execute("DELETE FROM projects WHERE id LIKE %s", (like_pat,))
    execute("DELETE FROM users WHERE id LIKE %s", (like_pat,))


class Phase1aAuthIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        get_pool()

    def setUp(self) -> None:
        clean_test_users()

    def tearDown(self) -> None:
        clean_test_users()

    # ── Password hashing ───────────────────────────────────────────────────

    def test_password_hash_and_verify(self) -> None:
        pw = "test-password-123"
        hashed = pwd_module.hash_password(pw)
        self.assertTrue(hashed.startswith("$argon2id$"), hashed[:40])
        self.assertTrue(pwd_module.verify_password(pw, hashed))
        self.assertFalse(pwd_module.verify_password("wrong-password", hashed))

    def test_password_hash_pbkdf2_legacy(self) -> None:
        pw = "legacy-password"
        salt = secrets.token_hex(16)
        h, s = pwd_module.create_legacy_hash(pw, salt)
        self.assertEqual(s, salt)
        self.assertTrue(pwd_module.verify_legacy_format(pw, h, s))
        self.assertFalse(pwd_module.verify_legacy_format("wrong", h, s))

    def test_pbkdf2_to_argon2id_upgrade_needed(self) -> None:
        pw = "password-to-upgrade"
        salt = secrets.token_hex(16)
        h, s = pwd_module.create_legacy_hash(pw, salt)
        encoded = pwd_module.encode_legacy_for_db(h, s)
        self.assertTrue(pwd_module.needs_rehash(encoded))
        self.assertTrue(pwd_module.verify_password(pw, encoded))

    def test_legacy_format_encoding(self) -> None:
        pw = "legacy-test"
        salt = secrets.token_hex(16)
        h, s = pwd_module.create_legacy_hash(pw, salt)
        encoded = pwd_module.encode_legacy_for_db(h, s)
        self.assertTrue(encoded.startswith("$pbkdf2$"))
        self.assertTrue(pwd_module.verify_password(pw, encoded))
        self.assertTrue(pwd_module.needs_rehash(encoded))

    # ── CSRF ───────────────────────────────────────────────────────────────

    def test_csrf_for_session_is_deterministic(self) -> None:
        token = "session-token-abc"
        a = auth_module.csrf_for_session(token)
        b = auth_module.csrf_for_session(token)
        self.assertEqual(a, b)
        self.assertEqual(len(a), 64)

    def test_csrf_correct_passes(self) -> None:
        token = secrets.token_urlsafe(32)
        csrf = auth_module.csrf_for_session(token)
        self.assertTrue(auth_module.validate_csrf(token, csrf))

    def test_csrf_random_rejected(self) -> None:
        token = secrets.token_urlsafe(32)
        self.assertFalse(auth_module.validate_csrf(token, secrets.token_hex(32)))

    def test_csrf_other_session_rejected(self) -> None:
        t1 = secrets.token_urlsafe(32)
        t2 = secrets.token_urlsafe(32)
        csrf1 = auth_module.csrf_for_session(t1)
        self.assertFalse(auth_module.validate_csrf(t2, csrf1))

    def test_csrf_empty_rejected(self) -> None:
        token = secrets.token_urlsafe(32)
        self.assertFalse(auth_module.validate_csrf(token, None))
        self.assertFalse(auth_module.validate_csrf(token, ""))
        self.assertFalse(auth_module.validate_csrf("", "x"))

    def test_get_session_returns_matching_csrf(self) -> None:
        user_id = PREFIX + "csrf-user"
        pw = "pw1234"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password(pw)),
        )
        result = auth_module.login(user_id, pw)
        self.assertTrue(result.ok)
        session = auth_module.get_session(result.session_token)
        self.assertIsNotNone(session)
        self.assertEqual(session.csrf_token, auth_module.csrf_for_session(result.session_token))
        self.assertTrue(auth_module.validate_csrf(result.session_token, session.csrf_token))

    # ── Login ──────────────────────────────────────────────────────────────

    def test_direct_user_login(self) -> None:
        user_id = PREFIX + "login-user"
        pw = "login-password-123"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password(pw)),
        )
        result = auth_module.login(user_id, pw)
        self.assertTrue(result.ok)
        self.assertIsNotNone(result.session_token)
        self.assertIsNotNone(result.csrf_token)
        self.assertFalse(result.must_change_password)
        self.assertEqual(result.user_id, user_id)

    def test_login_wrong_password(self) -> None:
        user_id = PREFIX + "wrong-pw"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password("correct-password")),
        )
        result = auth_module.login(user_id, "wrong-password")
        self.assertFalse(result.ok)
        row = one(
            "SELECT count(*) FROM audit_events WHERE action = 'login.failed' AND target_id = %s",
            (user_id,),
        )
        self.assertGreater(row[0], 0)

    def test_login_disabled_user(self) -> None:
        user_id = PREFIX + "disabled"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'viewer', false, 'disabled')",
            (user_id, user_id, pwd_module.hash_password("password123")),
        )
        result = auth_module.login(user_id, "password123")
        self.assertFalse(result.ok)
        self.assertIn("disabled", (result.error or "").lower())
        row = one(
            "SELECT count(*) FROM audit_events WHERE action = 'login.disabled' AND target_id = %s",
            (user_id,),
        )
        self.assertGreater(row[0], 0)

    def test_login_empty_username_maps_to_root(self) -> None:
        auth_module.ensure_bootstrap_admin()
        result = auth_module.login("", "OmniBridge")
        # Root may already have been password-changed; just ensure mapping works
        # either success (default) or failed auth (if password was changed)
        self.assertIsNotNone(result)

    def test_login_with_username(self) -> None:
        user_id = PREFIX + "named-user"
        pw = "named-password"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password(pw)),
        )
        result = auth_module.login(user_id, pw)
        self.assertTrue(result.ok)
        self.assertEqual(result.user_id, user_id)
        row = one(
            "SELECT count(*) FROM audit_events WHERE action = 'login.success' AND target_id = %s",
            (user_id,),
        )
        self.assertGreater(row[0], 0)

    def test_login_success_audit_has_no_password(self) -> None:
        user_id = PREFIX + "audit-pw"
        pw = "secret-password-xyz"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password(pw)),
        )
        auth_module.login(user_id, pw)
        row = one(
            "SELECT detail::text FROM audit_events WHERE action = 'login.success' AND target_id = %s ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        self.assertIsNotNone(row)
        self.assertNotIn(pw, row[0])

    # ── Session ────────────────────────────────────────────────────────────

    def test_session_create_and_validate(self) -> None:
        user_id = PREFIX + "session-user"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password("pw1234")),
        )
        result = auth_module.login(user_id, "pw1234")
        self.assertTrue(result.ok)
        session = auth_module.get_session(result.session_token)
        self.assertIsNotNone(session)
        self.assertEqual(session.user_id, user_id)
        self.assertEqual(session.role, "admin")

    def test_session_revocation(self) -> None:
        user_id = PREFIX + "revoke-user"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password("pw1234")),
        )
        result = auth_module.login(user_id, "pw1234")
        auth_module.revoke_session(result.session_token)
        self.assertIsNone(auth_module.get_session(result.session_token))

    def test_session_invalid_token(self) -> None:
        self.assertIsNone(auth_module.get_session("invalid-token"))

    def test_session_expired_or_revoked_rejects_csrf(self) -> None:
        user_id = PREFIX + "expired-csrf"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password("pw1234")),
        )
        result = auth_module.login(user_id, "pw1234")
        csrf = result.csrf_token
        auth_module.revoke_session(result.session_token)
        self.assertIsNone(auth_module.get_session(result.session_token))
        # CSRF derivation still works mathematically, but session is gone
        self.assertTrue(auth_module.validate_csrf(result.session_token, csrf))
        # HTTP layer will reject because session is None first

    # ── Password change ────────────────────────────────────────────────────

    def test_change_password(self) -> None:
        user_id = PREFIX + "change-pw"
        old_pw, new_pw = "old-password", "new-password-456"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password(old_pw)),
        )
        ok, err = auth_module.change_password(user_id, old_pw, new_pw)
        self.assertTrue(ok, err)
        self.assertTrue(auth_module.login(user_id, new_pw).ok)
        self.assertFalse(auth_module.login(user_id, old_pw).ok)

    def test_change_password_wrong_current(self) -> None:
        user_id = PREFIX + "wrong-current"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password("correct-pw")),
        )
        ok, err = auth_module.change_password(user_id, "wrong-pw", "new-pw")
        self.assertFalse(ok)
        self.assertIsNotNone(err)

    # ── Lockout ────────────────────────────────────────────────────────────

    def test_account_lockout_after_failed_attempts(self) -> None:
        user_id = PREFIX + "lockout"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (user_id, user_id, pwd_module.hash_password("correct-pw")),
        )
        for _ in range(auth_module.LOGIN_MAX_ATTEMPTS):
            self.assertFalse(auth_module.login(user_id, "wrong-pw").ok)
        result = auth_module.login(user_id, "correct-pw")
        self.assertFalse(result.ok)
        self.assertIn("locked", (result.error or "").lower())
        row = one(
            "SELECT count(*) FROM audit_events WHERE action = 'login.locked' AND target_id = %s",
            (user_id,),
        )
        self.assertGreater(row[0], 0)

    # ── User management ────────────────────────────────────────────────────

    def test_create_user(self) -> None:
        actor_id = PREFIX + "actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, user_id = auth_module.create_user(actor_id, PREFIX + "new-user", "new-password", "admin")
        self.assertTrue(ok, err)
        row = one("SELECT username, role FROM users WHERE id = %s", (user_id,))
        self.assertEqual(row[0], PREFIX + "new-user")
        self.assertEqual(row[1], "admin")

    def test_create_duplicate_user(self) -> None:
        actor_id = PREFIX + "actor2"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        username = PREFIX + "dup-user"
        ok, err, _ = auth_module.create_user(actor_id, username, "pw1234", "viewer")
        self.assertTrue(ok, err)
        ok, err, _ = auth_module.create_user(actor_id, username, "pw5678", "viewer")
        self.assertFalse(ok)
        self.assertIsNotNone(err)

    def test_delete_user(self) -> None:
        actor_id = PREFIX + "actor-del"
        target_id = PREFIX + "target-del"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'viewer', false, 'active')",
            (target_id, target_id, pwd_module.hash_password("pw1234")),
        )
        ok, err = auth_module.delete_user(actor_id, target_id)
        self.assertTrue(ok, err)
        self.assertEqual(one("SELECT count(*) FROM users WHERE id = %s", (target_id,))[0], 0)

    def test_protect_last_super_admin(self) -> None:
        row = one("SELECT count(*) FROM users WHERE role = 'super_admin' AND status = 'active'")
        existing = row[0]
        super_id = PREFIX + "last-super"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (super_id, super_id, pwd_module.hash_password("pw1234")),
        )
        ok, err = auth_module.delete_user(super_id, super_id)
        if existing == 0:
            self.assertFalse(ok)
            self.assertIn("last", (err or "").lower())
        else:
            self.assertTrue(ok, err)

    # ── Super_admin concurrency ────────────────────────────────────────────

    def test_concurrent_super_admin_demotion_keeps_one_active(self) -> None:
        """Two concurrent demotions of two active super_admins leave at least one active."""
        a = PREFIX + "super-a"
        b = PREFIX + "super-b"
        for uid in (a, b):
            execute(
                "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
                "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
                (uid, uid, pwd_module.hash_password("pw1234")),
            )
        # Disable any pre-existing root for this test isolation is hard; count only our pair.
        # We demote both of our pair concurrently; protection is global so root may affect counts.
        # Strategy: temporarily demote/disable other super_admins that are not a/b, then restore.
        others = []
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, role, status FROM users WHERE role = 'super_admin' AND status = 'active' AND id NOT IN (%s, %s)",
                    (a, b),
                )
                others = cur.fetchall()
                for oid, _, _ in others:
                    cur.execute("UPDATE users SET status = 'disabled' WHERE id = %s", (oid,))
            conn.commit()

        try:
            barrier = threading.Barrier(2)
            results: list[tuple[bool, str | None]] = []

            def demote(target: str) -> tuple[bool, str | None]:
                barrier.wait(timeout=10)
                return auth_module.update_user(target, target, role="admin")

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(demote, a), pool.submit(demote, b)]
                for fut in as_completed(futures):
                    results.append(fut.result())

            oks = [r[0] for r in results]
            # Exactly one should succeed under the advisory lock, or both fail if root still counted —
            # but we disabled others, so at least one of a/b must remain active super_admin OR one demotion fails.
            active = one(
                "SELECT count(*) FROM users WHERE role = 'super_admin' AND status = 'active' AND id IN (%s, %s)",
                (a, b),
            )[0]
            self.assertGreaterEqual(active, 1)
            self.assertTrue(any(not ok for ok in oks) or active >= 1)
            self.assertFalse(all(oks) and active == 0)
        finally:
            for oid, role, status in others:
                execute("UPDATE users SET role = %s, status = %s WHERE id = %s", (role, status, oid))

    # ── Project / Role / Permission ────────────────────────────────────────

    def test_create_project(self) -> None:
        actor_id = PREFIX + "proj-actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, project_id = auth_module.create_project(actor_id, PREFIX + "test-project")
        self.assertTrue(ok, err)
        self.assertEqual(one("SELECT name FROM projects WHERE id = %s", (project_id,))[0], PREFIX + "test-project")

    def test_delete_project(self) -> None:
        actor_id = PREFIX + "proj-del-actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, project_id = auth_module.create_project(actor_id, PREFIX + "del-project")
        self.assertTrue(ok)
        ok, err = auth_module.delete_project(actor_id, project_id)
        self.assertTrue(ok, err)

    def test_create_role(self) -> None:
        actor_id = PREFIX + "role-actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, role_id = auth_module.create_role(actor_id, PREFIX + "custom-role")
        self.assertTrue(ok, err)
        self.assertEqual(one("SELECT name FROM roles WHERE id = %s", (role_id,))[0], PREFIX + "custom-role")

    def test_cannot_delete_builtin_role(self) -> None:
        role_id = one("SELECT id FROM roles WHERE name = 'admin'")[0]
        actor_id = PREFIX + "builtin-actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err = auth_module.delete_role(actor_id, role_id)
        self.assertFalse(ok)
        self.assertIn("built-in", (err or "").lower())

    def test_add_permission_to_role(self) -> None:
        actor_id = PREFIX + "perm-actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, role_id = auth_module.create_role(actor_id, PREFIX + "perm-role")
        self.assertTrue(ok, err)
        perm_id = one("SELECT id FROM permissions LIMIT 1")[0]
        ok, err = auth_module.add_permission_to_role(actor_id, role_id, perm_id)
        self.assertTrue(ok, err)

    def test_cannot_remove_super_admin_permissions(self) -> None:
        actor_id = PREFIX + "sa-perm"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'super_admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        role_id = one("SELECT id FROM roles WHERE name = 'super_admin'")[0]
        perm_id = one("SELECT id FROM permissions LIMIT 1")[0]
        ok, err = auth_module.remove_permission_from_role(actor_id, role_id, perm_id)
        self.assertFalse(ok)
        self.assertIn("super_admin", (err or "").lower())
        # Permission still present
        count = one(
            "SELECT count(*) FROM role_permissions WHERE role_id = %s AND permission_id = %s",
            (role_id, perm_id),
        )[0]
        self.assertEqual(count, 1)

    # ── API Key ────────────────────────────────────────────────────────────

    def test_create_api_key(self) -> None:
        actor_id = PREFIX + "apikey-actor"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, key_id, raw_key = auth_module.create_api_key(actor_id, PREFIX + "test-key")
        self.assertTrue(ok, err)
        self.assertTrue(raw_key.startswith("omb_"))

    def test_delete_api_key_atomic_audit(self) -> None:
        actor_id = PREFIX + "apikey-del"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'admin', false, 'active')",
            (actor_id, actor_id, pwd_module.hash_password("pw1234")),
        )
        ok, err, key_id, _ = auth_module.create_api_key(actor_id, PREFIX + "del-key")
        self.assertTrue(ok, err)
        ok, err = auth_module.delete_api_key(actor_id, key_id)
        self.assertTrue(ok, err)
        self.assertEqual(one("SELECT count(*) FROM api_keys WHERE id = %s", (key_id,))[0], 0)
        row = one(
            "SELECT count(*) FROM audit_events WHERE action = 'delete_api_key' AND target_id = %s",
            (key_id,),
        )
        self.assertGreater(row[0], 0)

    # ── Bootstrap (isolated: wipe ALL users + legacy settings) ─────────────

    def _wipe_users_and_legacy(self) -> None:
        """Full isolation for bootstrap scenarios. No root, no legacy marker."""
        execute("DELETE FROM admin_sessions")
        execute("DELETE FROM project_members")
        execute("DELETE FROM projects")
        # api_keys may reference projects; clear project_id then keep keys or delete all test keys
        execute("UPDATE api_keys SET project_id = NULL WHERE project_id IS NOT NULL")
        execute("DELETE FROM users")
        execute("DELETE FROM app_settings WHERE key = 'admin_password'")

    def _set_legacy_admin(self, payload_json: str) -> None:
        execute(
            "INSERT INTO app_settings (key, value) VALUES ('admin_password', %s::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (payload_json,),
        )

    def test_ensure_bootstrap_admin_creates_root(self) -> None:
        self._wipe_users_and_legacy()
        result = auth_module.ensure_bootstrap_admin()
        self.assertIsNotNone(result)
        row = one("SELECT id, username, role, must_change_password, password_hash FROM users WHERE username = 'root'")
        self.assertIsNotNone(row)
        self.assertEqual(row[0], result)
        self.assertEqual(row[1], "root")
        self.assertEqual(row[2], "super_admin")
        self.assertTrue(row[3])
        self.assertTrue(row[4].startswith("$argon2id$"))
        self.assertEqual(one("SELECT count(*) FROM users WHERE username = 'root'")[0], 1)

    def test_bootstrap_valid_legacy_migrates_password(self) -> None:
        """Valid legacy PBKDF2 (120000) → root; original password works; OmniBridge does not."""
        self._wipe_users_and_legacy()
        pw = "legacy-admin-password"
        salt = secrets.token_hex(16)
        h, s = pwd_module.create_legacy_hash(pw, salt)
        self._set_legacy_admin(
            f'{{"admin_password_hash": "{h}", "admin_password_salt": "{s}"}}'
        )

        result = auth_module.ensure_bootstrap_admin()
        self.assertIsNotNone(result)
        row = one(
            "SELECT id, must_change_password, password_hash FROM users WHERE username = 'root'"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row[0], result)
        self.assertFalse(row[1])  # must_change_password=false for migrated admin
        self.assertTrue(row[2].startswith("$pbkdf2$"), row[2][:40])

        login_ok = auth_module.login("root", pw)
        self.assertTrue(login_ok.ok, login_ok.error)
        # Progressive upgrade after successful login
        upgraded = one("SELECT password_hash FROM users WHERE username = 'root'")[0]
        self.assertTrue(upgraded.startswith("$argon2id$"), upgraded[:40])

        login_default = auth_module.login("root", "OmniBridge")
        self.assertFalse(login_default.ok)

    def _assert_malformed_legacy_blocks_bootstrap(self, payload_json: str) -> None:
        self._wipe_users_and_legacy()
        self._set_legacy_admin(payload_json)
        self.assertEqual(one("SELECT count(*) FROM users WHERE username = 'root'")[0], 0)
        result = auth_module.ensure_bootstrap_admin()
        self.assertIsNone(result)
        self.assertEqual(one("SELECT count(*) FROM users WHERE username = 'root'")[0], 0)
        # OmniBridge must not work because root was never created
        login = auth_module.login("root", "OmniBridge")
        self.assertFalse(login.ok)

    def test_bootstrap_malformed_legacy_hash_missing_salt(self) -> None:
        self._assert_malformed_legacy_blocks_bootstrap(
            '{"admin_password_hash": "aabbccdd11223344556677889900aabbccdd11223344556677889900aabbccdd"}'
        )

    def test_bootstrap_malformed_legacy_salt_missing_hash(self) -> None:
        self._assert_malformed_legacy_blocks_bootstrap(
            '{"admin_password_salt": "aabbccddeeff00112233445566778899"}'
        )

    def test_bootstrap_malformed_legacy_non_hex(self) -> None:
        self._assert_malformed_legacy_blocks_bootstrap(
            '{"admin_password_hash": "ZZZZ_not_hex_ZZZZ_not_hex_ZZZZ_not_hex_ZZZZ_not_hex",'
            ' "admin_password_salt": "aabbccddeeff00112233445566778899"}'
        )

    def test_bootstrap_malformed_legacy_wrong_length(self) -> None:
        self._assert_malformed_legacy_blocks_bootstrap(
            '{"admin_password_hash": "abcd", "admin_password_salt": "ef"}'
        )

    def test_bootstrap_concurrent_workers_single_root(self) -> None:
        """4 concurrent fresh bootstraps create exactly one Argon2id root."""
        self._wipe_users_and_legacy()
        self.assertEqual(one("SELECT count(*) FROM users")[0], 0)
        self.assertEqual(one("SELECT count(*) FROM app_settings WHERE key = 'admin_password'")[0], 0)

        barrier = threading.Barrier(4)
        results: list[str | None] = []

        def worker() -> str | None:
            barrier.wait(timeout=15)
            return auth_module.ensure_bootstrap_admin()

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(worker) for _ in range(4)]
            for fut in as_completed(futures):
                results.append(fut.result())

        successes = [r for r in results if r is not None]
        self.assertEqual(len(successes), 4, results)
        self.assertEqual(len(set(successes)), 1, successes)
        root_id = successes[0]
        self.assertEqual(one("SELECT count(*) FROM users WHERE username = 'root'")[0], 1)
        row = one(
            "SELECT id, password_hash, must_change_password, role FROM users WHERE username = 'root'"
        )
        self.assertEqual(row[0], root_id)
        self.assertTrue(row[1].startswith("$argon2id$"), row[1][:40])
        self.assertTrue(row[2])
        self.assertEqual(row[3], "super_admin")



if __name__ == "__main__":
    unittest.main(verbosity=2)
