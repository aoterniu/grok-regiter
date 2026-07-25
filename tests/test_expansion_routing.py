from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from grok2api.domain.routing import router
from grok2api.providers.base import ModelSpec, ProviderUnavailable


def spec(provider: str, model_id: str, *, priority: int = 100) -> ModelSpec:
    return ModelSpec(
        id=model_id,
        provider=provider,
        upstream_id=model_id,
        capabilities=frozenset({"chat"}),
        priority=priority,
    )


class FeatureFlagTests(unittest.TestCase):
    def test_feature_flag_matrix_defaults_to_legacy_v1(self) -> None:
        from grok2api.features import openai_runtime_enabled, unified_router_enabled
        for runtime, unified, expected in (("0", "0", False), ("1", "0", False), ("0", "1", False), ("1", "1", True)):
            with self.subTest(runtime=runtime, unified=unified), patch.dict(os.environ, {"FEATURE_OPENAI_RUNTIME": runtime, "FEATURE_UNIFIED_ROUTER": unified}, clear=False):
                self.assertEqual(openai_runtime_enabled() and unified_router_enabled(), expected)

    def test_openai_does_not_enable_unified_router(self) -> None:
        from grok2api.features import openai_runtime_enabled, unified_router_enabled

        with patch.dict(os.environ, {"FEATURE_OPENAI_RUNTIME": "1", "FEATURE_UNIFIED_ROUTER": "0"}, clear=False):
            self.assertTrue(openai_runtime_enabled())
            self.assertFalse(unified_router_enabled())

        with patch.dict(os.environ, {"FEATURE_OPENAI_RUNTIME": "1", "FEATURE_UNIFIED_ROUTER": "true"}, clear=False):
            self.assertTrue(unified_router_enabled())


class RouterConflictTests(unittest.TestCase):
    def test_duplicate_model_requires_explicit_provider(self) -> None:
        models = [spec("grok", "shared-model"), spec("openai", "shared-model")]
        with patch.object(router, "all_models", return_value=models):
            with self.assertRaisesRegex(ProviderUnavailable, "multiple providers"):
                router.resolve(model_id="shared-model")
            self.assertEqual(
                "openai",
                router.resolve(model_id="shared-model", explicit_provider="openai").provider,
            )
            self.assertEqual(
                "grok",
                router.resolve(model_id="shared-model", explicit_provider="grok").provider,
            )

    def test_priority_is_not_used_to_hide_a_cross_provider_conflict(self) -> None:
        models = [spec("openai", "shared-model", priority=1), spec("grok", "shared-model", priority=999)]
        with patch.object(router, "all_models", return_value=models):
            with self.assertRaises(ProviderUnavailable):
                router.resolve(model_id="shared-model")
