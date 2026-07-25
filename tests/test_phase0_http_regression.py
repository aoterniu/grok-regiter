from __future__ import annotations

import os
import unittest

# HTTP regression tests are hermetic and must never probe the default local
# PostgreSQL/Redis endpoints, even when the production default is hybrid.
os.environ["GROK2API_STORE_BACKEND"] = "file"
os.environ["GROK2API_WORKERS"] = "1"
from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock, patch

try:
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from grok2api import app as gateway
    from grok2api.domain.routing import router
    from grok2api.providers.base import ModelSpec, ProviderUnavailable
    from grok2api.providers.openai import runtime as openai_runtime
    from grok2api.pool.auth import GrokCredentials
    import grok2api.config as gateway_config
    import grok2api.store as gateway_store
    import grok2api.store.pg as gateway_pg
except ModuleNotFoundError as exc:
    if exc.name not in {"fastapi", "pydantic", "httpx"}:
        raise
    TestClient = gateway = router = ModelSpec = ProviderUnavailable = openai_runtime = GrokCredentials = None  # type: ignore[assignment]

if gateway is not None:
    gateway_config.STORE_BACKEND = "file"
    gateway_config.DATABASE_URL = ""
    gateway_config.REDIS_URL = ""
    gateway_store.STORE_BACKEND = "file"
    gateway_pg.DATABASE_URL = ""


@unittest.skipUnless(gateway is not None, "gateway test dependencies are not installed")
class Phase0HttpRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        gateway.app.dependency_overrides[gateway.require_api_key] = lambda: None
        self.client = TestClient(gateway.app, raise_server_exceptions=False)

    def tearDown(self) -> None:
        gateway.app.dependency_overrides.pop(gateway.require_api_key, None)

    @staticmethod
    def _flags(runtime: str, unified: str):
        return patch.dict(
            os.environ,
            {"FEATURE_OPENAI_RUNTIME": runtime, "FEATURE_UNIFIED_ROUTER": unified},
            clear=False,
        )

    def test_models_real_http_feature_flag_matrix(self) -> None:
        legacy = [{"id": "grok-legacy", "object": "model", "owned_by": "xai"}]
        unified = [{"id": "openai-unified", "object": "model", "owned_by": "openai", "provider": "openai"}]
        for runtime_enabled, unified_enabled in (("0", "0"), ("1", "0"), ("0", "1"), ("1", "1")):
            with self.subTest(runtime=runtime_enabled, unified=unified_enabled), self._flags(runtime_enabled, unified_enabled), patch.object(gateway, "load_models_from_cache", return_value=legacy), patch.object(router, "public_models", return_value=unified) as routed:
                response = self.client.get("/v1/models")
                self.assertEqual(response.status_code, 200)
                data = response.json()["data"]
                if runtime_enabled == unified_enabled == "1":
                    self.assertEqual(data, unified)
                    routed.assert_called_once_with()
                else:
                    self.assertEqual(data, legacy)
                    routed.assert_not_called()

    def test_unified_model_catalog_failure_does_not_silently_return_legacy(self) -> None:
        legacy = [{"id": "grok-legacy", "object": "model", "owned_by": "xai"}]
        with self._flags("1", "1"), patch.object(gateway, "load_models_from_cache", return_value=legacy) as fallback, patch.object(router, "public_models", side_effect=RuntimeError("database details")):
            response = self.client.get("/v1/models")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("database details", response.text)
        fallback.assert_not_called()

    def _legacy_patches(self, stack: ExitStack) -> AsyncMock:
        creds = GrokCredentials(
            token="test-grok-token",
            email="phase0@example.invalid",
            auth_key="phase0-account",
            expires_at=None,
        )
        stack.enter_context(patch.object(gateway, "resolve_model", return_value="grok-test"))
        stack.enter_context(patch.object(gateway, "_resolve_conversation_affinity", return_value=(None, None, None, False)))
        stack.enter_context(patch.object(gateway, "_resolve_anthropic_affinity", return_value=(None, None, None, False)))
        stack.enter_context(patch.object(gateway, "_responses_affinity", return_value=(None, None, "none", None, False)))
        stack.enter_context(patch.object(gateway, "_pick_account_chain_timed", return_value=([creds], 0.1)))
        stack.enter_context(patch.object(gateway.account_pool, "report_success", return_value=None))
        stack.enter_context(patch.object(gateway, "_record_usage_safe", return_value=None))
        stack.enter_context(patch.object(gateway, "_note_request_metrics", return_value=None))
        collector = stack.enter_context(
            patch.object(
                gateway,
                "_collect_completion",
                new=AsyncMock(
                    return_value=(
                        "phase0 fake upstream response",
                        "",
                        "stop",
                        {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
                        None,
                    )
                ),
            )
        )
        return collector

    def test_chat_real_http_feature_flag_matrix(self) -> None:
        route = router.Route(
            provider="openai",
            model=ModelSpec(
                id="shared-chat",
                provider="openai",
                upstream_id="openai-upstream",
                capabilities=frozenset({"chat"}),
            ),
        )
        payload = {"model": "shared-chat", "messages": [{"role": "user", "content": "hello"}], "stream": False}
        for runtime_enabled, unified_enabled in (("0", "0"), ("1", "0"), ("0", "1"), ("1", "1")):
            with self.subTest(runtime=runtime_enabled, unified=unified_enabled), ExitStack() as stack:
                stack.enter_context(self._flags(runtime_enabled, unified_enabled))
                resolve_spy = stack.enter_context(patch.object(router, "resolve", return_value=route))
                openai_spy = stack.enter_context(
                    patch.object(
                        openai_runtime.provider,
                        "chat_response",
                        new=AsyncMock(return_value=JSONResponse({"path": "openai"})),
                    )
                )
                collector = self._legacy_patches(stack)
                response = self.client.post("/v1/chat/completions", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("X-OmniBridge-Version", response.headers)
                if runtime_enabled == unified_enabled == "1":
                    self.assertEqual(response.json(), {"path": "openai"})
                    resolve_spy.assert_called_once()
                    openai_spy.assert_awaited_once()
                    collector.assert_not_awaited()
                else:
                    self.assertEqual(
                        response.json()["choices"][0]["message"]["content"],
                        "phase0 fake upstream response",
                    )
                    resolve_spy.assert_not_called()
                    openai_spy.assert_not_awaited()
                    collector.assert_awaited_once()

    def test_legacy_chat_stream_keeps_compatibility_headers_without_network(self) -> None:
        async def fake_events():
            yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        def fake_stream_proxy(**_kwargs):
            return fake_events()

        payload = {"model": "grok-test", "messages": [{"role": "user", "content": "hello"}], "stream": True}
        with self._flags("0", "0"), ExitStack() as stack:
            self._legacy_patches(stack)
            stack.enter_context(patch.object(gateway, "_stream_proxy_with_failover", side_effect=fake_stream_proxy))
            response = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("data: [DONE]", response.text)
        self.assertEqual(response.headers.get("X-Grok2API-Accounts"), "1")
        self.assertIn("X-OmniBridge-Version", response.headers)

    def test_provider_errors_do_not_silently_fall_back_to_grok(self) -> None:
        payload = {"model": "shared-chat", "messages": [{"role": "user", "content": "hello"}]}
        with self._flags("1", "1"), patch.object(router, "resolve", side_effect=ProviderUnavailable("ambiguous provider")), patch.object(gateway, "_pick_account_chain_timed") as legacy:
            response = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("ambiguous provider", response.json()["error"]["message"])
        legacy.assert_not_called()

        with self._flags("1", "1"), patch.object(router, "resolve", side_effect=RuntimeError("router failed")), patch.object(gateway, "_pick_account_chain_timed") as legacy:
            response = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(response.status_code, 500)
        legacy.assert_not_called()
        self.assertNotIn("router failed", response.text)

    def test_legacy_chat_responses_and_messages_use_fake_upstream(self) -> None:
        requests = (
            ("/v1/chat/completions", {"model": "grok-test", "messages": [{"role": "user", "content": "hello"}], "stream": False}),
            ("/v1/responses", {"model": "grok-test", "input": "hello", "stream": False}),
            ("/v1/messages", {"model": "grok-test", "max_tokens": 32, "messages": [{"role": "user", "content": "hello"}], "stream": False}),
        )
        for runtime_enabled in ("0", "1"):
            with self.subTest(runtime=runtime_enabled), self._flags(runtime_enabled, "0"), ExitStack() as stack:
                collector = self._legacy_patches(stack)
                for path, payload in requests:
                    response = self.client.post(path, json=payload)
                    self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
                    self.assertIn("X-OmniBridge-Version", response.headers)
                self.assertEqual(collector.await_count, len(requests))


if __name__ == "__main__":
    unittest.main()
