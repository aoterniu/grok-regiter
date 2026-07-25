from __future__ import annotations

import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

try:
    from grok2api.providers.openai.runtime import OpenAIProvider
except ModuleNotFoundError as exc:  # minimal source-only checkout
    if exc.name != "httpx":
        raise
    OpenAIProvider = None  # type: ignore[assignment,misc]


@unittest.skipUnless(OpenAIProvider is not None, "httpx is not installed")
class RefreshLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_distributed_lock_waits_for_reloaded_token(self) -> None:
        provider = OpenAIProvider()
        fresh = {
            "id": "account-1",
            "access_token": "new-token",
            "refresh_token": "new-refresh",
            "expires_at": time.time() + 3600,
        }
        provider._acquire_refresh_lock = AsyncMock(return_value=("redis", None))
        provider._wait_for_refresh = AsyncMock(return_value=fresh)

        result = await provider._refresh_if_needed(
            {"id": "account-1", "access_token": "old", "refresh_token": "old-refresh", "expires_at": time.time() - 1}
        )

        self.assertIs(result, fresh)
        provider._wait_for_refresh.assert_awaited_once_with("account-1")

    async def test_missing_fencing_version_fails_closed(self) -> None:
        provider = OpenAIProvider()
        provider._acquire_refresh_lock = AsyncMock(return_value=("redis", object()))
        provider._release_refresh_lock = AsyncMock()
        stale = {"id": "account-1", "access_token": "old", "refresh_token": "rotating", "expires_at": time.time() - 1}
        with patch("grok2api.providers.openai.runtime.repository.get_account", Mock(return_value=stale)):
            from grok2api.providers.base import ProviderUnavailable
            with self.assertRaises(ProviderUnavailable):
                await provider._refresh_if_needed(stale)

    async def test_refresh_rotation_uses_fencing_version(self) -> None:
        provider = OpenAIProvider()
        stale = {
            "id": "account-1",
            "access_token": "expired-access",
            "refresh_token": "refresh-before-rotation",
            "expires_at": time.time() - 1,
            "token_version": 7,
        }
        lock = object()
        provider._acquire_refresh_lock = AsyncMock(return_value=("redis", lock))
        provider._release_refresh_lock = AsyncMock()
        response = Mock(status_code=200)
        response.json.return_value = {
            "access_token": "fresh-access",
            "refresh_token": "refresh-after-rotation",
            "expires_in": 3600,
        }
        client = AsyncMock()
        client.post.return_value = response
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = None
        with patch.dict(
            "os.environ",
            {
                "GROK2API_OPENAI_TOKEN_URL": "https://oauth.invalid/token",
                "GROK2API_OPENAI_CLIENT_ID": "test-client",
            },
            clear=False,
        ), patch(
            "grok2api.providers.openai.runtime.repository.get_account",
            Mock(return_value=dict(stale)),
        ), patch(
            "grok2api.providers.openai.runtime.repository.update_tokens",
            Mock(return_value=True),
        ) as update, patch(
            "grok2api.providers.openai.runtime.httpx.AsyncClient",
            return_value=context,
        ):
            result = await provider._refresh_if_needed(dict(stale))

        self.assertEqual(result["access_token"], "fresh-access")
        self.assertEqual(result["refresh_token"], "refresh-after-rotation")
        update.assert_called_once()
        self.assertEqual(update.call_args.kwargs["expected_version"], 7)
        self.assertEqual(update.call_args.kwargs["refresh_token"], "refresh-after-rotation")
        client.post.assert_awaited_once()
        self.assertEqual(
            client.post.call_args.kwargs["data"]["refresh_token"],
            "refresh-before-rotation",
        )
        provider._release_refresh_lock.assert_awaited_once_with("redis", lock)

    async def test_cas_loser_returns_persisted_winner(self) -> None:
        provider = OpenAIProvider()
        stale = {
            "id": "account-1",
            "access_token": "expired-access",
            "refresh_token": "refresh-before",
            "expires_at": time.time() - 1,
            "token_version": 9,
        }
        winner = {
            "id": "account-1",
            "access_token": "persisted-winner",
            "refresh_token": "persisted-rotation",
            "expires_at": time.time() + 3600,
            "token_version": 10,
        }
        provider._acquire_refresh_lock = AsyncMock(return_value=("redis", object()))
        provider._release_refresh_lock = AsyncMock()
        response = Mock(status_code=200)
        response.json.return_value = {
            "access_token": "losing-result",
            "refresh_token": "losing-rotation",
            "expires_in": 3600,
        }
        client = AsyncMock()
        client.post.return_value = response
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = None
        with patch.dict(
            "os.environ",
            {
                "GROK2API_OPENAI_TOKEN_URL": "https://oauth.invalid/token",
                "GROK2API_OPENAI_CLIENT_ID": "test-client",
            },
            clear=False,
        ), patch(
            "grok2api.providers.openai.runtime.repository.get_account",
            Mock(side_effect=[dict(stale), dict(winner)]),
        ), patch(
            "grok2api.providers.openai.runtime.repository.update_tokens",
            Mock(return_value=False),
        ), patch(
            "grok2api.providers.openai.runtime.httpx.AsyncClient",
            return_value=context,
        ):
            result = await provider._refresh_if_needed(dict(stale))

        self.assertEqual(result["access_token"], "persisted-winner")
        self.assertNotEqual(result["access_token"], "losing-result")

    async def test_lock_owner_rereads_and_skips_duplicate_refresh(self) -> None:
        provider = OpenAIProvider()
        fresh = {
            "id": "account-1",
            "access_token": "new-token",
            "refresh_token": "new-refresh",
            "expires_at": time.time() + 3600,
        }
        lock = object()
        provider._acquire_refresh_lock = AsyncMock(return_value=("redis", lock))
        provider._release_refresh_lock = AsyncMock()
        with patch("grok2api.providers.openai.runtime.repository.get_account", Mock(return_value=fresh)), patch("grok2api.providers.openai.runtime.httpx.AsyncClient") as client:
            result = await provider._refresh_if_needed(
                {"id": "account-1", "access_token": "old", "refresh_token": "old-refresh", "expires_at": time.time() - 1}
            )

        self.assertIs(result, fresh)
        client.assert_not_called()
        provider._release_refresh_lock.assert_awaited_once_with("redis", lock)
