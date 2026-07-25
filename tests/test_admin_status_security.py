from __future__ import annotations

import unittest
from unittest.mock import patch

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from grok2api.admin import admin_routes, settings_store
    from grok2api import app as gateway
except ModuleNotFoundError as exc:
    if exc.name not in {"fastapi", "pydantic", "httpx"}:
        raise
    FastAPI = TestClient = admin_routes = gateway = None  # type: ignore[assignment]

SENSITIVE = {"settings", "auth_key", "token", "email", "upstream", "proxy", "registration", "provider"}


def keys_recursive(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key.lower()
            yield from keys_recursive(child)
    elif isinstance(value, list):
        for child in value:
            yield from keys_recursive(child)


@unittest.skipUnless(admin_routes is not None, "FastAPI dependencies are not installed")
class AdminStatusSecurityTests(unittest.TestCase):
    def setUp(self):
        self.api = FastAPI()
        self.api.include_router(admin_routes.router)
        self.client = TestClient(self.api)

    def _request(self, **kwargs):
        with patch.object(admin_routes, "is_setup_needed", return_value=False), patch.object(admin_routes, "verify_session_token", return_value=False):
            return self.client.get("/admin/api/status", **kwargs)

    def test_public_status_allowlist_for_all_invalid_credentials(self):
        cases = ({}, {"headers": {"X-Admin-Token": "invalid"}}, {"headers": {"Authorization": "Bearer invalid"}}, {"cookies": {"g2a_admin": "invalid"}})
        for options in cases:
            response = self._request(**options)
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(set(body), {"ok", "authenticated", "setup_needed", "version"})
            self.assertFalse(body["authenticated"])
            self.assertFalse(set(keys_recursive(body)) & SENSITIVE)

    def test_direct_call_explicit_none_uses_the_same_public_view(self):
        class Request:
            headers = {}
            cookies = {}
        import asyncio
        with patch.object(admin_routes, "is_setup_needed", return_value=False), patch.object(admin_routes, "verify_session_token", return_value=False):
            body = asyncio.run(admin_routes.admin_status(Request(), None))
        self.assertEqual(set(body), {"ok", "authenticated", "setup_needed", "version"})

    def test_valid_session_receives_legacy_admin_status_shape(self):
        patches = [
            patch.object(admin_routes, "is_setup_needed", return_value=False),
            patch.object(admin_routes, "verify_session_token", return_value=True),
            patch.object(admin_routes.accounts, "account_status", return_value={"active_count": 1}),
            patch.object(admin_routes.apikeys, "stats", return_value={"total": 1}),
            patch.object(admin_routes.account_pool, "pool_summary", return_value={"live": 1, "total": 1, "mode": "round_robin"}),
            patch.object(admin_routes, "load_models_from_cache", return_value=[]),
            patch.object(admin_routes, "get_public_settings", return_value={}),
            patch.object(admin_routes.token_maintainer, "status", return_value={}),
            patch.object(admin_routes.model_health, "status", return_value={}),
            patch.object(admin_routes.conversation_affinity, "status", return_value={}),
            patch.object(admin_routes, "_usage_light", return_value={}),
            patch.object(admin_routes, "get_account_mode", return_value="round_robin"),
        ]
        with __import__("contextlib").ExitStack() as stack:
            for item in patches: stack.enter_context(item)
            old_store, old_reg = admin_routes._status_store_cache, admin_routes._status_reg_cache
            admin_routes._status_store_cache, admin_routes._status_store_at = {"backend": "test"}, __import__("time").time()
            admin_routes._status_reg_cache, admin_routes._status_reg_at = {"available": True}, __import__("time").time()
            try:
                response = self.client.get("/admin/api/status", headers={"X-Admin-Token": "valid"})
            finally:
                admin_routes._status_store_cache, admin_routes._status_reg_cache = old_store, old_reg
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["authenticated"])
        self.assertIn("pool", body)
        self.assertIn("settings", body)

    def test_real_session_create_verify_http_and_revoke_lifecycle(self):
        state = {"sessions": {}}

        def load_state():
            return {"sessions": dict(state.get("sessions") or {})}

        def save_state(value, immediate=False):
            _ = immediate
            state.clear()
            state.update(value)

        patches = [
            patch.object(settings_store, "_redis_admin_sessions", return_value=False),
            patch.object(settings_store, "_load", side_effect=load_state),
            patch.object(settings_store, "_save", side_effect=save_state),
            patch.object(admin_routes, "is_setup_needed", return_value=False),
            patch.object(admin_routes.accounts, "account_status", return_value={"active_count": 1}),
            patch.object(admin_routes.apikeys, "stats", return_value={"total": 1}),
            patch.object(admin_routes.account_pool, "pool_summary", return_value={"live": 1, "total": 1, "mode": "round_robin"}),
            patch.object(admin_routes, "load_models_from_cache", return_value=[]),
            patch.object(admin_routes, "get_public_settings", return_value={}),
            patch.object(admin_routes, "get_account_mode", return_value="round_robin"),
            patch.object(admin_routes.token_maintainer, "status", return_value={}),
            patch.object(admin_routes.model_health, "status", return_value={}),
            patch.object(admin_routes.conversation_affinity, "status", return_value={}),
            patch.object(admin_routes, "_usage_light", return_value={}),
        ]
        with __import__("contextlib").ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            old_store, old_reg = admin_routes._status_store_cache, admin_routes._status_reg_cache
            admin_routes._status_store_cache, admin_routes._status_store_at = {"backend": "test"}, __import__("time").time()
            admin_routes._status_reg_cache, admin_routes._status_reg_at = {"available": True}, __import__("time").time()
            try:
                token = settings_store.create_session_token()
                self.assertTrue(settings_store.verify_session_token(token))
                response = self.client.get("/admin/api/status", headers={"X-Admin-Token": token})
                self.assertTrue(response.json()["authenticated"])
                settings_store.revoke_session(token)
                self.assertFalse(settings_store.verify_session_token(token))
                response = self.client.get("/admin/api/status", headers={"X-Admin-Token": token})
                self.assertEqual(set(response.json()), {"ok", "authenticated", "setup_needed", "version"})
                self.assertFalse(response.json()["authenticated"])
            finally:
                admin_routes._status_store_cache, admin_routes._status_reg_cache = old_store, old_reg

    def test_health_http_response_is_minimal(self):
        api = FastAPI()
        api.add_api_route("/health", gateway.health, methods=["GET"])
        body = TestClient(api).get("/health").json()
        self.assertEqual(set(body), {"status", "version", "ready"})
        self.assertFalse(set(keys_recursive(body)) & SENSITIVE)
