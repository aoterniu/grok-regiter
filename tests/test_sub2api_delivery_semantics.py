from __future__ import annotations

import unittest
from unittest.mock import patch

from grok2api.upstream import sub2api_client


class Sub2ApiDeliverySemanticsTests(unittest.TestCase):
    def test_remote_failure_is_reported_without_raising_registration_error(self) -> None:
        cfg = {
            "auto_push_on_register": True,
            "enabled": True,
            "base_url": "https://sub2api.invalid",
            "email": "admin@example.invalid",
            "password": "test-only",
        }
        account_ids = ["local-account-1", "local-account-2"]
        with patch.object(
            sub2api_client,
            "push_account",
            side_effect=RuntimeError("remote unavailable"),
        ), patch.object(sub2api_client.time, "sleep", return_value=None):
            result = sub2api_client.maybe_auto_push_registered_accounts(
                account_ids,
                cfg=cfg,
                source="phase0-test",
            )

        self.assertFalse(result["ok"])
        self.assertFalse(result["skipped"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["success"], 0)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(
            [entry["account_id"] for entry in result["results"]],
            account_ids,
        )

    def test_disabled_delivery_is_a_safe_noop(self) -> None:
        result = sub2api_client.maybe_auto_push_registered_accounts(
            ["local-account-1"],
            cfg={"auto_push_on_register": False},
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "auto_push_on_register_disabled")


if __name__ == "__main__":
    unittest.main()
