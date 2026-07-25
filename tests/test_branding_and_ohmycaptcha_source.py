from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grok2api.branding import product_name
from grok2api.captcha.source import OhMyCaptchaSourceResolver, SourceConfig, SourceResolutionError, validate_source


class BrandingTests(unittest.TestCase):
    def test_omnibridge_display_name_is_overridable_without_legacy_env_changes(self) -> None:
        with patch.dict(os.environ, {"OMNIBRIDGE_PRODUCT_NAME": "Test Bridge"}, clear=False):
            self.assertEqual(product_name(), "Test Bridge")


class OhMyCaptchaSourceResolverTests(unittest.TestCase):
    def test_sibling_is_resolved_from_project_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            expected = Path(temp) / "ohmycaptcha"
            self.assertEqual(
                OhMyCaptchaSourceResolver().resolve(root, SourceConfig(mode="sibling")).build_context,
                expected.resolve(),
            )

    def test_custom_relative_path_is_resolved_from_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = OhMyCaptchaSourceResolver().resolve(root, SourceConfig(mode="custom", source_dir="vendor/ohmycaptcha"))
            self.assertEqual(source.build_context, (root / "vendor/ohmycaptcha").resolve())
            self.assertEqual(validate_source(source), ["source directory does not exist"])

    def test_image_mode_requires_an_image_and_has_no_build_context(self) -> None:
        resolver = OhMyCaptchaSourceResolver()
        with self.assertRaises(SourceResolutionError):
            resolver.resolve(Path.cwd(), SourceConfig(mode="image"))
        source = resolver.resolve(Path.cwd(), SourceConfig(mode="image", image="example/ohmy:pin"))
        self.assertIsNone(source.build_context)
        self.assertEqual(validate_source(source), [])
