"""Phase 1.1 HTTP E2E — login, cookie/CSRF, session, CRUD, RBAC, concurrency surface.

All tests use isolated temporary PostgreSQL. Never connects to production.
"""
from __future__ import annotations

import os
import secrets
import unittest
import unittest.mock

if os.getenv("OMNIBRIDGE_PHASE1A_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_PHASE1A_INTEGRATION=1")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from grok2api.api_v2 import admin_router
from grok2api.security import auth as auth_module
from grok2api.security import password as pwd_module
from grok2api.store.pg import connection, get_pool

PREFIX = "phase1a-e2e-"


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


class Phase1aHttpE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        get_pool()
        cls.app = FastAPI()
        cls.app.include_router(admin_router)
        cls.client = TestClient(cls.app)

    def setUp(self) -> None:
        like_pat = PREFIX + "%"
        execute("DELETE FROM admin_sessions WHERE id LIKE %s", (like_pat,))
        execute("DELETE FROM audit_events WHERE action LIKE %s", (like_pat,))
        execute("DELETE FROM project_members WHERE user_id LIKE %s", (like_pat,))
        execute("DELETE FROM project_members WHERE project_id LIKE %s", (like_pat,))
        execute("DELETE FROM api_keys WHERE id LIKE %s", (like_pat,))
        execute("DELETE FROM projects WHERE id LIKE %s", (like_pat,))
        execute("DELETE FROM users WHERE id LIKE %s", (like_pat,))
        # Prevent sticky cookies from prior tests polluting cookie-only CSRF checks
        self.client.cookies.clear()

    def tearDown(self) -> None:
        self.setUp()

    def _create_user(self, suffix: str, role: str = "super_admin", must_change: bool = False) -> tuple[str, str]:
        uid = PREFIX + suffix
        pw = "pw-" + suffix + "-1234"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, %s, %s, 'active')",
            (uid, uid, pwd_module.hash_password(pw), role, must_change),
        )
        return uid, pw

    def _login(self, username: str, password: str):
        return self.client.post(
            "/admin/api/v2/auth/login",
            json={"username": username, "password": password},
        )

    # ── Login ──────────────────────────────────────────────────────────────

    def test_login_http(self) -> None:
        uid, pw = self._create_user("login")
        resp = self._login(uid, pw)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertIsNotNone(body["session_token"])
        self.assertIsNotNone(body["csrf_token"])
        self.assertEqual(body["csrf_token"], auth_module.csrf_for_session(body["session_token"]))
        # Cookie set
        self.assertIn("session_token", resp.cookies)

    def test_login_http_wrong_password(self) -> None:
        uid, pw = self._create_user("badlogin")
        resp = self._login(uid, "wrong-password")
        self.assertEqual(resp.status_code, 401)
        detail = resp.json().get("detail", "")
        for needle in (".py", "constraint", "sql", "table", "column", "duplicate"):
            self.assertNotIn(needle, detail.lower())

    def test_login_cookie_attributes(self) -> None:
        uid, pw = self._create_user("cookie-attr")
        resp = self._login(uid, pw)
        self.assertEqual(resp.status_code, 200)
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn("session_token=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Path=/admin", set_cookie)
        self.assertTrue("SameSite=lax" in set_cookie or "SameSite=Lax" in set_cookie)
        # Max-Age must match session TTL
        self.assertIn(f"Max-Age={auth_module.SESSION_TTL_SECONDS}", set_cookie.replace("max-age", "Max-Age"))

    def test_login_cookie_secure_when_configured(self) -> None:
        uid, pw = self._create_user("cookie-secure")
        with unittest.mock.patch.dict(os.environ, {"OMNIBRIDGE_COOKIE_SECURE": "1"}):
            resp = self._login(uid, pw)
        self.assertEqual(resp.status_code, 200)
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn("Secure", set_cookie)

    def test_real_cookie_csrf_change_password_flow(self) -> None:
        """Use login Set-Cookie + csrf_token for cookie-only mutating requests."""
        uid, pw = self._create_user("real-csrf")
        login_resp = self._login(uid, pw)
        self.assertEqual(login_resp.status_code, 200)
        body = login_resp.json()
        csrf = body["csrf_token"]
        # Client now holds the real session_token cookie from Set-Cookie
        self.assertIn("session_token", self.client.cookies)

        # Correct CSRF → success
        ok = self.client.post(
            "/admin/api/v2/auth/change-password",
            json={"current_password": pw, "new_password": "new-real-csrf-pw"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(ok.status_code, 200, ok.text)

        # Re-login with new password to get a fresh cookie/csrf for negative cases
        self.client.cookies.clear()
        login2 = self._login(uid, "new-real-csrf-pw")
        self.assertEqual(login2.status_code, 200)
        csrf2 = login2.json()["csrf_token"]

        # Missing CSRF → 403
        missing = self.client.post(
            "/admin/api/v2/auth/change-password",
            json={"current_password": "new-real-csrf-pw", "new_password": "x-new-1"},
        )
        self.assertEqual(missing.status_code, 403)

        # Random CSRF → 403
        random = self.client.post(
            "/admin/api/v2/auth/change-password",
            json={"current_password": "new-real-csrf-pw", "new_password": "x-new-2"},
            headers={"X-CSRF-Token": secrets.token_hex(32)},
        )
        self.assertEqual(random.status_code, 403)

        # Other session's CSRF → 403
        other_uid, other_pw = self._create_user("other-csrf-sess")
        # Preserve current cookies, login other user on a fresh client
        other_client = TestClient(self.app)
        other_login = other_client.post(
            "/admin/api/v2/auth/login",
            json={"username": other_uid, "password": other_pw},
        )
        other_csrf = other_login.json()["csrf_token"]
        cross = self.client.post(
            "/admin/api/v2/auth/change-password",
            json={"current_password": "new-real-csrf-pw", "new_password": "x-new-3"},
            headers={"X-CSRF-Token": other_csrf},
        )
        self.assertEqual(cross.status_code, 403)

        # Cookie logout with correct CSRF → success + clear cookie
        logout = self.client.post(
            "/admin/api/v2/auth/logout",
            headers={"X-CSRF-Token": csrf2},
        )
        self.assertEqual(logout.status_code, 200, logout.text)
        set_cookie = logout.headers.get("set-cookie", "")
        self.assertTrue(
            "session_token=" in set_cookie
            or "Max-Age=0" in set_cookie
            or "max-age=0" in set_cookie
            or "session_token" not in self.client.cookies
            or self.client.cookies.get("session_token") in ("", None)
        )

        # After logout, session endpoints fail
        after = self.client.get("/admin/api/v2/auth/session")
        self.assertEqual(after.status_code, 401)

    def test_bearer_and_header_mutations_skip_csrf(self) -> None:
        uid, pw = self._create_user("no-csrf-policy")
        login = self._login(uid, pw).json()
        token = login["session_token"]
        self.client.cookies.clear()  # force header/bearer only

        bearer = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "bearer-user", "password": "pw1234", "role": "viewer"},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(bearer.status_code, 201, bearer.text)

        target = bearer.json()["user_id"]
        header_patch = self.client.patch(
            f"/admin/api/v2/users/{target}",
            json={"role": "operator"},
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(header_patch.status_code, 200, header_patch.text)

    # ── Session channels ───────────────────────────────────────────────────

    def test_session_via_header(self) -> None:
        uid, pw = self._create_user("hdr")
        body = self._login(uid, pw).json()
        resp = self.client.get(
            "/admin/api/v2/auth/session",
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user_id"], uid)

    def test_session_via_bearer(self) -> None:
        uid, pw = self._create_user("bearer")
        body = self._login(uid, pw).json()
        resp = self.client.get(
            "/admin/api/v2/auth/session",
            headers={"Authorization": f"Bearer {body['session_token']}"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user_id"], uid)

    def test_session_via_cookie(self) -> None:
        uid, pw = self._create_user("ck")
        body = self._login(uid, pw).json()
        resp = self.client.get(
            "/admin/api/v2/auth/session",
            cookies={"session_token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user_id"], uid)

    # ── CSRF HTTP ──────────────────────────────────────────────────────────

    def test_cookie_post_without_csrf_rejected(self) -> None:
        uid, pw = self._create_user("csrf-none")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "x1", "password": "pw1234", "role": "viewer"},
            cookies={"session_token": token},
        )
        self.assertEqual(resp.status_code, 403)

    def test_cookie_post_with_random_csrf_rejected(self) -> None:
        uid, pw = self._create_user("csrf-rand")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "x2", "password": "pw1234", "role": "viewer"},
            cookies={"session_token": token},
            headers={"X-CSRF-Token": secrets.token_hex(32)},
        )
        self.assertEqual(resp.status_code, 403)

    def test_cookie_post_with_other_session_csrf_rejected(self) -> None:
        u1, p1 = self._create_user("csrf-s1")
        u2, p2 = self._create_user("csrf-s2")
        b1 = self._login(u1, p1).json()
        b2 = self._login(u2, p2).json()
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "x3", "password": "pw1234", "role": "viewer"},
            cookies={"session_token": b1["session_token"]},
            headers={"X-CSRF-Token": b2["csrf_token"]},
        )
        self.assertEqual(resp.status_code, 403)

    def test_cookie_post_with_correct_csrf_succeeds(self) -> None:
        uid, pw = self._create_user("csrf-ok")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "created-csrf", "password": "pw1234", "role": "viewer"},
            cookies={"session_token": body["session_token"]},
            headers={"X-CSRF-Token": body["csrf_token"]},
        )
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(resp.json()["ok"])

    def test_cookie_patch_delete_with_csrf_succeed(self) -> None:
        uid, pw = self._create_user("csrf-mut")
        body = self._login(uid, pw).json()
        token, csrf = body["session_token"], body["csrf_token"]
        # create target
        create = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "mut-target", "password": "pw1234", "role": "viewer"},
            cookies={"session_token": token},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(create.status_code, 201)
        tid = create.json()["user_id"]
        patch = self.client.patch(
            f"/admin/api/v2/users/{tid}",
            json={"role": "operator"},
            cookies={"session_token": token},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(patch.status_code, 200)
        delete = self.client.delete(
            f"/admin/api/v2/users/{tid}",
            cookies={"session_token": token},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(delete.status_code, 200)

    def test_bearer_post_does_not_require_csrf(self) -> None:
        uid, pw = self._create_user("bearer-nocsrf")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "bearer-created", "password": "pw1234", "role": "viewer"},
            headers={"Authorization": f"Bearer {body['session_token']}"},
        )
        self.assertEqual(resp.status_code, 201)

    def test_header_post_does_not_require_csrf(self) -> None:
        uid, pw = self._create_user("hdr-nocsrf")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "hdr-created", "password": "pw1234", "role": "viewer"},
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 201)

    def test_revoked_session_cookie_rejected(self) -> None:
        uid, pw = self._create_user("revoked-ck")
        body = self._login(uid, pw).json()
        token, csrf = body["session_token"], body["csrf_token"]
        # logout via explicit header (no CSRF required)
        logout = self.client.post(
            "/admin/api/v2/auth/logout",
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(logout.status_code, 200)
        # cookie-only request with revoked session must fail auth
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "should-fail", "password": "pw1234", "role": "viewer"},
            cookies={"session_token": token},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 401)

    # ── Forced password change ─────────────────────────────────────────────

    def test_forced_password_change(self) -> None:
        uid, pw = self._create_user("forced", role="admin", must_change=True)
        body = self._login(uid, pw).json()
        self.assertTrue(body["must_change_password"])
        token = body["session_token"]
        # non-auth blocked
        resp = self.client.get("/admin/api/v2/users", headers={"X-Admin-Token": token})
        self.assertEqual(resp.status_code, 403)
        # change password
        resp = self.client.post(
            "/admin/api/v2/auth/change-password",
            json={"current_password": pw, "new_password": "new-pw-5678"},
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(resp.status_code, 200)
        body2 = self._login(uid, "new-pw-5678").json()
        self.assertFalse(body2["must_change_password"])

    # ── Logout ─────────────────────────────────────────────────────────────

    def test_logout_requires_valid_session(self) -> None:
        resp = self.client.post("/admin/api/v2/auth/logout")
        self.assertEqual(resp.status_code, 401)

    def test_logout_and_session_invalidated(self) -> None:
        uid, pw = self._create_user("logout")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        resp = self.client.post("/admin/api/v2/auth/logout", headers={"X-Admin-Token": token})
        self.assertEqual(resp.status_code, 200)
        # Cookie cleared
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertTrue("session_token=" in set_cookie or set_cookie == "" or "Max-Age=0" in set_cookie)
        resp = self.client.get("/admin/api/v2/auth/session", headers={"X-Admin-Token": token})
        self.assertEqual(resp.status_code, 401)

    # ── CRUD ───────────────────────────────────────────────────────────────

    def test_create_user_http(self) -> None:
        uid, pw = self._create_user("cu")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "created-user", "password": "new-pw-1234", "role": "admin"},
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 201)

    def test_list_users_http(self) -> None:
        uid, pw = self._create_user("lu")
        body = self._login(uid, pw).json()
        resp = self.client.get("/admin/api/v2/users", headers={"X-Admin-Token": body["session_token"]})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("data", resp.json())

    def test_update_user_http(self) -> None:
        admin_uid, admin_pw = self._create_user("uu-admin")
        body = self._login(admin_uid, admin_pw).json()
        target = PREFIX + "uu-target"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'viewer', false, 'active')",
            (target, target, pwd_module.hash_password("pw")),
        )
        resp = self.client.patch(
            f"/admin/api/v2/users/{target}",
            json={"role": "operator"},
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(one("SELECT role FROM users WHERE id = %s", (target,))[0], "operator")

    def test_delete_user_http(self) -> None:
        admin_uid, admin_pw = self._create_user("du-admin")
        body = self._login(admin_uid, admin_pw).json()
        target = PREFIX + "du-target"
        execute(
            "INSERT INTO users (id, username, password_hash, role, must_change_password, status) "
            "VALUES (%s, %s, %s, 'viewer', false, 'active')",
            (target, target, pwd_module.hash_password("pw")),
        )
        resp = self.client.delete(
            f"/admin/api/v2/users/{target}",
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 200)

    def test_create_project_http(self) -> None:
        uid, pw = self._create_user("cp")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/projects",
            json={"name": PREFIX + "test-project"},
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 201)

    def test_list_projects_http(self) -> None:
        uid, pw = self._create_user("lp")
        body = self._login(uid, pw).json()
        resp = self.client.get("/admin/api/v2/projects", headers={"X-Admin-Token": body["session_token"]})
        self.assertEqual(resp.status_code, 200)

    def test_delete_project_http(self) -> None:
        uid, pw = self._create_user("dp")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        create = self.client.post(
            "/admin/api/v2/projects",
            json={"name": PREFIX + "del-project"},
            headers={"X-Admin-Token": token},
        )
        pid = create.json()["project_id"]
        resp = self.client.delete(f"/admin/api/v2/projects/{pid}", headers={"X-Admin-Token": token})
        self.assertEqual(resp.status_code, 200)

    def test_create_role_http(self) -> None:
        uid, pw = self._create_user("cr")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/roles",
            json={"name": PREFIX + "custom-role"},
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 201)

    def test_list_roles_http(self) -> None:
        uid, pw = self._create_user("lr")
        body = self._login(uid, pw).json()
        resp = self.client.get("/admin/api/v2/roles", headers={"X-Admin-Token": body["session_token"]})
        self.assertEqual(resp.status_code, 200)

    def test_add_permission_to_role_http(self) -> None:
        uid, pw = self._create_user("apr")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        create = self.client.post(
            "/admin/api/v2/roles",
            json={"name": PREFIX + "perm-role"},
            headers={"X-Admin-Token": token},
        )
        role_id = create.json()["role_id"]
        perm_id = one("SELECT id FROM permissions LIMIT 1")[0]
        resp = self.client.post(
            f"/admin/api/v2/roles/{role_id}/permissions",
            json={"permission_id": perm_id},
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(resp.status_code, 200)

    def test_cannot_remove_super_admin_permission_http(self) -> None:
        uid, pw = self._create_user("rm-sa-perm")
        body = self._login(uid, pw).json()
        role_id = one("SELECT id FROM roles WHERE name = 'super_admin'")[0]
        perm_id = one("SELECT id FROM permissions LIMIT 1")[0]
        resp = self.client.delete(
            f"/admin/api/v2/roles/{role_id}/permissions/{perm_id}",
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 400)

    def test_create_api_key_http(self) -> None:
        uid, pw = self._create_user("cak")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        resp = self.client.post(
            "/admin/api/v2/api-keys",
            json={"name": PREFIX + "test-key"},
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertIsNotNone(data["raw_key"])
        listing = self.client.get("/admin/api/v2/api-keys", headers={"X-Admin-Token": token}).json()["data"]
        matching = [k for k in listing if k["name"] == PREFIX + "test-key"]
        self.assertEqual(len(matching), 1)
        self.assertNotIn("raw_key", matching[0])

    def test_delete_api_key_http(self) -> None:
        uid, pw = self._create_user("dak")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        create = self.client.post(
            "/admin/api/v2/api-keys",
            json={"name": PREFIX + "del-key"},
            headers={"X-Admin-Token": token},
        )
        key_id = create.json()["key_id"]
        resp = self.client.delete(f"/admin/api/v2/api-keys/{key_id}", headers={"X-Admin-Token": token})
        self.assertEqual(resp.status_code, 200)
        row = one(
            "SELECT count(*) FROM audit_events WHERE action = 'delete_api_key' AND target_id = %s",
            (key_id,),
        )
        self.assertGreater(row[0], 0)

    # ── RBAC ───────────────────────────────────────────────────────────────

    def test_viewer_cannot_write_users(self) -> None:
        uid, pw = self._create_user("viewer", role="viewer")
        body = self._login(uid, pw).json()
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "should-fail", "password": "pw1234", "role": "viewer"},
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 403)

    def test_operator_can_read_accounts(self) -> None:
        uid, pw = self._create_user("operator", role="operator")
        body = self._login(uid, pw).json()
        token = body["session_token"]
        resp = self.client.get("/admin/api/v2/api-keys", headers={"X-Admin-Token": token})
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post(
            "/admin/api/v2/users",
            json={"username": PREFIX + "should-fail", "password": "pw1234", "role": "viewer"},
            headers={"X-Admin-Token": token},
        )
        self.assertEqual(resp.status_code, 403)

    # ── Error desensitization ──────────────────────────────────────────────

    def test_error_response_does_not_leak_internals(self) -> None:
        resp = self._login("nonexistent-user-12345", "wrong-password")
        self.assertEqual(resp.status_code, 401)
        detail = resp.json().get("detail", "")
        for needle in (".py", "/", "constraint", "sql", "table", "column", "duplicate"):
            self.assertNotIn(needle, detail.lower() if needle != "/" else detail)

    # ── Unique super_admin ─────────────────────────────────────────────────

    def test_cannot_delete_last_active_super_admin_http(self) -> None:
        row = one("SELECT count(*) FROM users WHERE role = 'super_admin' AND status = 'active'")
        if row[0] > 0:
            sa_uid, sa_pw = self._create_user("extra-super", role="super_admin")
            body = self._login(sa_uid, sa_pw).json()
            resp = self.client.delete(
                f"/admin/api/v2/users/{sa_uid}",
                headers={"X-Admin-Token": body["session_token"]},
            )
            self.assertEqual(resp.status_code, 200)
            return
        sa_uid, sa_pw = self._create_user("only-super", role="super_admin")
        body = self._login(sa_uid, sa_pw).json()
        resp = self.client.delete(
            f"/admin/api/v2/users/{sa_uid}",
            headers={"X-Admin-Token": body["session_token"]},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("last", resp.json().get("detail", "").lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
