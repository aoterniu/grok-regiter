"""Isolated Redis lock/TTL integration checks launched by the Phase 0 gate."""
from __future__ import annotations

import asyncio
import os
import time

if os.getenv("OMNIBRIDGE_PHASE0_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_PHASE0_INTEGRATION=1")

from grok2api.providers.openai import repository
from grok2api.providers.openai.runtime import OpenAIProvider
import grok2api.providers.openai.runtime as runtime
from grok2api.store import redis_client
from grok2api.store.pg import connection, get_pool

ACCOUNT_ID = "phase0-redis-fencing"


def _delete_account() -> None:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM provider_accounts WHERE id=%s", (ACCOUNT_ID,))
        conn.commit()


async def main() -> None:
    get_pool()
    client = redis_client.get_client()
    assert client is not None and client.ping()
    stale_keys = list(client.scan_iter(match="*:lock:token-refresh:phase0-*"))
    if stale_keys:
        client.delete(*stale_keys)

    # Raw owner-token semantics.
    raw_key = redis_client.key("lock", "phase0-owner")
    client.delete(raw_key)
    assert redis_client.set_nx_ex(raw_key, "owner-a", 1)
    assert not redis_client.set_nx_ex(raw_key, "owner-b", 1)
    assert not redis_client.compare_and_delete(raw_key, "not-owner")
    assert redis_client.get_str(raw_key) == "owner-a"
    assert redis_client.renew_if_owner(raw_key, "owner-a", 1)
    assert not redis_client.renew_if_owner(raw_key, "not-owner", 10)
    await asyncio.sleep(1.15)
    assert redis_client.set_nx_ex(raw_key, "owner-b", 5)
    assert not redis_client.compare_and_delete(raw_key, "owner-a")
    assert redis_client.get_str(raw_key) == "owner-b"
    assert redis_client.compare_and_delete(raw_key, "owner-b")

    # Provider locks use the same owner token. A late release after TTL expiry
    # must not delete the successor's lock.
    previous_ttl = runtime._REFRESH_LOCK_TTL_SEC
    runtime._REFRESH_LOCK_TTL_SEC = 1
    provider_a = OpenAIProvider()
    provider_b = OpenAIProvider()
    try:
        kind_a, lock_a = await provider_a._acquire_refresh_lock("phase0-lock")
        assert kind_a == "redis" and lock_a is not None
        kind_busy, lock_busy = await provider_b._acquire_refresh_lock("phase0-lock")
        assert kind_busy == "redis" and lock_busy is None
        await asyncio.sleep(1.15)
        kind_b, lock_b = await provider_b._acquire_refresh_lock("phase0-lock")
        assert kind_b == "redis" and lock_b is not None
        await provider_a._release_refresh_lock(kind_a, lock_a)
        assert redis_client.get_str(lock_b[0]) == lock_b[1]

        # PostgreSQL fencing remains authoritative when Redis ownership expires.
        _delete_account()
        repository.save_account(
            {
                "id": ACCOUNT_ID,
                "email": "phase0-redis@example.invalid",
                "access_token": "test-before-expiry",
                "refresh_token": "test-before-rotation",
                "expires_at": time.time() + 3600,
            }
        )
        stale = repository.get_account(ACCOUNT_ID, include_tokens=True)
        version = stale["token_version"]
        assert repository.update_tokens(
            ACCOUNT_ID,
            access_token="test-successor",
            refresh_token="test-successor-rotation",
            expires_at=time.time() + 3600,
            expected_version=version,
        )
        assert not repository.update_tokens(
            ACCOUNT_ID,
            access_token="test-late-owner",
            refresh_token="test-late-owner-rotation",
            expires_at=time.time() + 3600,
            expected_version=version,
        )
        winner = repository.get_account(ACCOUNT_ID, include_tokens=True)
        assert winner["access_token"] == "test-successor"
        assert winner["token_version"] == version + 1
        await provider_b._release_refresh_lock(kind_b, lock_b)
    finally:
        runtime._REFRESH_LOCK_TTL_SEC = previous_ttl
        _delete_account()
        client.delete(raw_key)
        for key in client.scan_iter(match="*:lock:token-refresh:phase0-*"):
            client.delete(key)

    print("phase0 redis ttl/owner-token/CAS integration: PASS")


if __name__ == "__main__":
    asyncio.run(main())
