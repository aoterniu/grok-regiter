from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from grok2api.store import redis_client


class RedisLockSafetyTests(unittest.TestCase):
    def test_compare_and_delete_fails_closed_when_lua_is_unavailable(self) -> None:
        client = Mock()
        client.eval.side_effect = RuntimeError("lua unavailable")
        with patch.object(redis_client, "get_client", return_value=client):
            self.assertFalse(redis_client.compare_and_delete("lock", "owner"))
        client.get.assert_not_called()
        client.delete.assert_not_called()

    def test_renew_fails_closed_when_lua_is_unavailable(self) -> None:
        client = Mock()
        client.eval.side_effect = RuntimeError("lua unavailable")
        with patch.object(redis_client, "get_client", return_value=client):
            self.assertFalse(redis_client.renew_if_owner("lock", "owner", 30))
        client.get.assert_not_called()
        client.expire.assert_not_called()


if __name__ == "__main__":
    unittest.main()
