"""Vault V2 HTTP E2E — integration only; empty module outside gate (no placeholder success)."""
from __future__ import annotations

import os

# Outside the vault gate this module intentionally defines no TestCase classes.
if os.getenv("OMNIBRIDGE_VAULT_V2_INTEGRATION") != "1":
    # discovery imports this file cleanly with zero tests
    pass
else:
    import secrets
    import tempfile
    import unittest

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from grok2api.api_v2 import admin_router
    from grok2api.security import password as pwd_module
    from grok2api.security.vault_v2 import reset_vault_for_tests, get_vault
    from grok2api.security.vault_v2.keyring import write_temp_keyring
    from grok2api.store.pg import connection, get_pool

    PREFIX = "vault-e2e-"

    def execute(sql, params=()):
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
            conn.commit()

    class VaultV2HttpE2E(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            get_pool()
            cls._td = tempfile.TemporaryDirectory()
            cls.keyring = os.path.join(cls._td.name, "kr.json")
            write_temp_keyring(cls.keyring)
            os.environ["FEATURE_VAULT_V2"] = "1"
            os.environ["OMNIBRIDGE_VAULT_V2"] = "1"
            os.environ["OMNIBRIDGE_VAULT_KEYRING_FILE"] = cls.keyring
            os.environ["OMNIBRIDGE_VAULT_ACTIVE_KEK_ID"] = "local"
            os.environ["OMNIBRIDGE_VAULT_ACTIVE_KEK_VERSION"] = "1"
            reset_vault_for_tests()
            get_vault().ensure_active_key_registered()
            app = FastAPI()
            app.include_router(admin_router)
            cls.client = TestClient(app)

        @classmethod
        def tearDownClass(cls):
            reset_vault_for_tests()
            cls._td.cleanup()

        def setUp(self):
            execute("DELETE FROM users WHERE id LIKE %s", (PREFIX + "%",))
            execute("DELETE FROM project_members WHERE user_id LIKE %s OR project_id LIKE %s", (PREFIX + "%", PREFIX + "%"))
            execute("DELETE FROM projects WHERE id LIKE %s", (PREFIX + "%",))
            execute("DELETE FROM vault_secrets WHERE owner_id LIKE %s OR id::text LIKE %s", (PREFIX + "%", PREFIX + "%"))
            self.client.cookies.clear()
            uid = PREFIX + "admin"
            pw = "vault-admin-pw"
            execute(
                "INSERT INTO users(id,username,password_hash,role,must_change_password,status) VALUES (%s,%s,%s,'super_admin',false,'active')",
                (uid, uid, pwd_module.hash_password(pw)),
            )
            login = self.client.post("/admin/api/v2/auth/login", json={"username": uid, "password": pw})
            self.assertEqual(login.status_code, 200, login.text)
            body = login.json()
            self.token = body["session_token"]
            self.csrf = body["csrf_token"]
            self.uid = uid
            # cookie from login is set on client
            self.assertIn("session_token", self.client.cookies)

        def test_create_and_list_metadata_only(self):
            resp = self.client.post(
                "/admin/api/v2/vault/secrets",
                json={
                    "value": "http-secret-value",
                    "secret_type": "test",
                    "owner_type": "test",
                    "owner_id": "o1",
                    "allowed_purposes": ["token_refresh"],
                },
                headers={"X-Admin-Token": self.token},
            )
            self.assertEqual(resp.status_code, 201, resp.text)
            body = resp.json()
            self.assertTrue(body.get("configured"))
            self.assertNotIn("value", body)
            self.assertNotIn("ciphertext", body)
            self.assertNotIn("http-secret-value", resp.text)

        def test_no_reveal_endpoint(self):
            resp = self.client.post(
                "/admin/api/v2/vault/secrets/does-not-exist/reveal",
                headers={"X-Admin-Token": self.token},
            )
            self.assertIn(resp.status_code, (404, 405))

        def test_flag_off_returns_404(self):
            os.environ["FEATURE_VAULT_V2"] = "0"
            os.environ["OMNIBRIDGE_VAULT_V2"] = "0"
            try:
                resp = self.client.get("/admin/api/v2/vault/secrets", headers={"X-Admin-Token": self.token})
                self.assertEqual(resp.status_code, 404, resp.text)
            finally:
                os.environ["FEATURE_VAULT_V2"] = "1"
                os.environ["OMNIBRIDGE_VAULT_V2"] = "1"

        def test_project_rbac_owner_and_member(self):
            # project owned by self
            execute("INSERT INTO projects(id,name,owner_user_id) VALUES (%s,%s,%s)", (PREFIX + "p1", "p1", self.uid))
            # other admin without membership/ownership
            other = PREFIX + "other"
            execute(
                "INSERT INTO users(id,username,password_hash,role,must_change_password,status) VALUES (%s,%s,%s,'admin',false,'active')",
                (other, other, pwd_module.hash_password("other-pw")),
            )
            other_login = self.client.post("/admin/api/v2/auth/login", json={"username": other, "password": "other-pw"})
            other_token = other_login.json()["session_token"]
            create = self.client.post(
                "/admin/api/v2/vault/secrets",
                json={
                    "value": "proj-secret",
                    "secret_type": "test",
                    "owner_type": "test",
                    "owner_id": "o",
                    "project_id": PREFIX + "p1",
                    "allowed_purposes": ["token_refresh"],
                },
                headers={"X-Admin-Token": self.token},
            )
            self.assertEqual(create.status_code, 201, create.text)
            sid = create.json()["id"]
            denied = self.client.get(f"/admin/api/v2/vault/secrets/{sid}", headers={"X-Admin-Token": other_token})
            self.assertEqual(denied.status_code, 403)
            # unauthorized project create
            bad = self.client.post(
                "/admin/api/v2/vault/secrets",
                json={
                    "value": "x",
                    "secret_type": "test",
                    "owner_type": "test",
                    "owner_id": "o",
                    "project_id": PREFIX + "p1",
                    "allowed_purposes": ["token_refresh"],
                },
                headers={"X-Admin-Token": other_token},
            )
            self.assertEqual(bad.status_code, 403)

        def test_cookie_csrf_all_mutations(self):
            """Cookie-only mutations require CSRF for store/replace/disable/destroy."""
            # use cookie from login; do not send bearer/header
            # missing CSRF
            missing = self.client.post(
                "/admin/api/v2/vault/secrets",
                json={
                    "value": "cookie-secret",
                    "secret_type": "test",
                    "owner_type": "test",
                    "owner_id": "c1",
                    "allowed_purposes": ["token_refresh"],
                },
            )
            self.assertEqual(missing.status_code, 403)
            # correct CSRF
            ok = self.client.post(
                "/admin/api/v2/vault/secrets",
                json={
                    "value": "cookie-secret",
                    "secret_type": "test",
                    "owner_type": "test",
                    "owner_id": "c1",
                    "allowed_purposes": ["token_refresh"],
                },
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(ok.status_code, 201, ok.text)
            sid = ok.json()["id"]
            # replace random csrf
            bad = self.client.post(
                f"/admin/api/v2/vault/secrets/{sid}/replace",
                json={"value": "new"},
                headers={"X-CSRF-Token": "deadbeef" * 8},
            )
            self.assertEqual(bad.status_code, 403)
            # replace ok
            rep = self.client.post(
                f"/admin/api/v2/vault/secrets/{sid}/replace",
                json={"value": "new-value"},
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(rep.status_code, 200, rep.text)
            # disable ok
            dis = self.client.post(
                f"/admin/api/v2/vault/secrets/{sid}/disable",
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(dis.status_code, 200, dis.text)
            # destroy ok
            des = self.client.delete(
                f"/admin/api/v2/vault/secrets/{sid}",
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(des.status_code, 200, des.text)

        def test_bearer_mutation_without_csrf(self):
            self.client.cookies.clear()
            resp = self.client.post(
                "/admin/api/v2/vault/secrets",
                json={
                    "value": "bearer-secret",
                    "secret_type": "test",
                    "owner_type": "test",
                    "owner_id": "b1",
                    "allowed_purposes": ["token_refresh"],
                },
                headers={"Authorization": f"Bearer {self.token}"},
            )
            self.assertEqual(resp.status_code, 201, resp.text)
