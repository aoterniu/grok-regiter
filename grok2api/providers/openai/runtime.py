"""OpenAI-compatible OAuth runtime.

This intentionally targets a configured upstream rather than embedding undocumented
ChatGPT endpoints.  It supports standard bearer forwarding and RFC 6749 refresh;
protocol registration can populate the same encrypted account representation.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any, AsyncIterator

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from grok2api.providers.base import ModelSpec, ProviderUnavailable
from grok2api.providers.openai import repository
from grok2api.store.redis_client import compare_and_delete, key as redis_key, redis_enabled, set_nx_ex

_REFRESH_LOCK_TTL_SEC = 45
_REFRESH_WAIT_SEC = 12.0
_local_refresh_locks: dict[str, asyncio.Lock] = {}


class OpenAIProvider:
    name = "openai"

    @staticmethod
    def base_url() -> str:
        return (os.getenv("GROK2API_OPENAI_UPSTREAM_BASE") or "").strip().rstrip("/")

    @staticmethod
    def refresh_url() -> str:
        return (os.getenv("GROK2API_OPENAI_TOKEN_URL") or "").strip()

    async def list_models(self) -> list[ModelSpec]:
        return repository.list_models()

    @staticmethod
    def _needs_refresh(account: dict[str, Any]) -> bool:
        try:
            expires = account.get("expires_at")
            return bool(expires and float(expires) <= time.time() + 90)
        except (TypeError, ValueError):
            return True

    async def _acquire_refresh_lock(self, account_id: str) -> tuple[str, Any]:
        """Acquire a Redis lock, with a single-process fallback for dev mode."""
        if await asyncio.to_thread(redis_enabled):
            lock_key = redis_key("lock", "token-refresh", account_id)
            token = f"{uuid.uuid4().hex}:{time.time():.6f}"
            acquired = await asyncio.to_thread(set_nx_ex, lock_key, token, _REFRESH_LOCK_TTL_SEC)
            return ("redis", (lock_key, token) if acquired else None)
        lock = _local_refresh_locks.setdefault(account_id, asyncio.Lock())
        if lock.locked():
            return ("local", None)
        await lock.acquire()
        return ("local", lock)

    async def _release_refresh_lock(self, kind: str, value: Any) -> None:
        if kind == "redis" and isinstance(value, tuple):
            await asyncio.to_thread(compare_and_delete, value[0], value[1])
        elif kind == "local" and isinstance(value, asyncio.Lock) and value.locked():
            value.release()

    async def _wait_for_refresh(self, account_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + _REFRESH_WAIT_SEC
        while time.monotonic() < deadline:
            await asyncio.sleep(0.15)
            fresh = await asyncio.to_thread(repository.get_account, account_id, include_tokens=True)
            if fresh and not self._needs_refresh(fresh):
                return fresh
        raise ProviderUnavailable("OpenAI token refresh is already in progress")

    async def _refresh_if_needed(self, account: dict[str, Any]) -> dict[str, Any]:
        if not self._needs_refresh(account):
            return account
        account_id = str(account.get("id") or "")
        if not account_id:
            raise ProviderUnavailable("OpenAI account is missing an id")
        kind, lock = await self._acquire_refresh_lock(account_id)
        if lock is None:
            return await self._wait_for_refresh(account_id)
        try:
            # A competing worker can finish between our first read and lock
            # acquisition; always re-read before sending an OAuth refresh.
            current = await asyncio.to_thread(repository.get_account, account_id, include_tokens=True)
            if current and not self._needs_refresh(current):
                return current
            account = current or account
            try:
                token_version = int(account["token_version"])
            except (KeyError, TypeError, ValueError) as exc:
                # Never turn a missing fencing version into an unconditional
                # overwrite; re-import/re-read is safer than token loss.
                raise ProviderUnavailable("OpenAI token record has no fencing version") from exc
            url = self.refresh_url()
            client_id = (os.getenv("GROK2API_OPENAI_CLIENT_ID") or "").strip()
            if not url:
                raise ProviderUnavailable("OpenAI access token expired; configure token refresh or re-import the account")
            if not client_id:
                raise ProviderUnavailable("GROK2API_OPENAI_CLIENT_ID is required for refresh")

            refresh_ref = account.get("refresh_secret_ref")
            if refresh_ref:
                with repository.reveal_token(
                    refresh_ref, purpose="token_refresh", account_id=account_id, service="openai_runtime"
                ) as refresh:
                    if not refresh:
                        raise ProviderUnavailable("OpenAI access token expired; configure token refresh or re-import the account")
                    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                        response = await client.post(
                            url,
                            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
                        )
            else:
                refresh = account.get("refresh_token")
                if not refresh:
                    raise ProviderUnavailable("OpenAI access token expired; configure token refresh or re-import the account")
                async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                    response = await client.post(
                        url,
                        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
                    )

            if response.status_code >= 400:
                await asyncio.to_thread(
                    repository.mark_failure,
                    account_id,
                    status_code=response.status_code,
                    message=f"token refresh failed ({response.status_code})",
                )
                raise ProviderUnavailable("OpenAI token refresh failed")
            try:
                data = response.json()
                token = str(data["access_token"])
            except (ValueError, KeyError, TypeError) as exc:
                raise ProviderUnavailable("OpenAI refresh response did not contain access_token") from exc
            ttl = data.get("expires_in")
            expiry = time.time() + float(ttl) if ttl else account.get("expires_at")
            won = await asyncio.to_thread(
                repository.update_tokens,
                account_id,
                access_token=token,
                refresh_token=data.get("refresh_token"),
                expires_at=expiry,
                expected_version=token_version,
            )
            if not won:
                winner = await asyncio.to_thread(repository.get_account, account_id, include_tokens=True)
                if winner and not self._needs_refresh(winner):
                    return winner
                raise ProviderUnavailable("OpenAI token refresh lost its fencing race")
            # Legacy rows keep in-memory tokens for the request; Vault rows re-read refs next call.
            account["expires_at"] = expiry
            if not account.get("access_secret_ref"):
                account["access_token"] = token
                account["refresh_token"] = data.get("refresh_token") or account.get("refresh_token")
            else:
                account.pop("access_token", None)
                account.pop("refresh_token", None)
            return account
        finally:
            await self._release_refresh_lock(kind, lock)

    async def chat_response(self, payload: dict[str, Any], *, model: ModelSpec | None = None) -> JSONResponse | StreamingResponse:
        base = self.base_url()
        if not base:
            raise ProviderUnavailable("OpenAI runtime is not configured (set GROK2API_OPENAI_UPSTREAM_BASE)")
        account = repository.select_account(model=model.id if model else payload.get("model"))
        if not account:
            raise ProviderUnavailable("no healthy OpenAI account is available")
        try:
            account = await self._refresh_if_needed(account)
            body = dict(payload)
            if model:
                body["model"] = model.upstream_id
            url = f"{base}/chat/completions"
            proxy = account.get("proxy_binding") or None
            account_id = str(account.get("id") or "")
            access_ref = account.get("access_secret_ref")
            legacy_token = account.get("access_token")

            if body.get("stream"):
                async def iterator() -> AsyncIterator[bytes]:
                    # Hold reveal context for the entire stream lifetime when using Vault refs.
                    cm = (
                        repository.reveal_token(
                            access_ref,
                            purpose="upstream_request",
                            account_id=account_id,
                            service="openai_runtime",
                        )
                        if access_ref
                        else None
                    )
                    try:
                        if cm is not None:
                            token = cm.__enter__()
                        else:
                            token = legacy_token
                        if not token:
                            repository.mark_failure(account_id, status_code=None, message="missing access token")
                            yield b"data: {\"error\":{\"message\":\"OpenAI account has no usable access token\",\"type\":\"provider_error\"}}\n\n"
                            return
                        headers = {
                            "Authorization": f"Bearer {token}",
                            "Accept": "text/event-stream",
                        }
                        async with httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(900.0, connect=15.0, read=180.0)) as client:
                            async with client.stream("POST", url, headers=headers, json=body) as upstream:
                                if upstream.status_code >= 400:
                                    repository.mark_failure(account_id, status_code=upstream.status_code, message=f"upstream {upstream.status_code}")
                                    yield b"data: {\"error\":{\"message\":\"OpenAI upstream request failed\",\"type\":\"provider_error\"}}\n\n"
                                    return
                                async for chunk in upstream.aiter_raw():
                                    yield chunk
                    except httpx.HTTPError:
                        repository.mark_failure(account_id, status_code=None, message="upstream network error")
                        yield b"data: {\"error\":{\"message\":\"OpenAI upstream network error\",\"type\":\"provider_error\"}}\n\n"
                    finally:
                        if cm is not None:
                            cm.__exit__(None, None, None)
                return StreamingResponse(iterator(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

            # Non-streaming: reveal only for the request duration
            if access_ref:
                with repository.reveal_token(
                    access_ref, purpose="upstream_request", account_id=account_id, service="openai_runtime"
                ) as token:
                    if not token:
                        raise ProviderUnavailable("OpenAI account has no usable access token")
                    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
                    async with httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(900.0, connect=15.0, read=180.0)) as client:
                        upstream = await client.post(url, headers=headers, json=body)
            else:
                if not legacy_token:
                    raise ProviderUnavailable("OpenAI account has no usable access token")
                headers = {"Authorization": f"Bearer {legacy_token}", "Accept": "application/json"}
                async with httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(900.0, connect=15.0, read=180.0)) as client:
                    upstream = await client.post(url, headers=headers, json=body)
            if upstream.status_code >= 400:
                repository.mark_failure(account_id, status_code=upstream.status_code, message=f"upstream {upstream.status_code}")
                return JSONResponse(
                    status_code=upstream.status_code,
                    content={
                        "error": {
                            "code": "provider_error",
                            "message": "OpenAI upstream request failed",
                            "type": "provider_error",
                            "retryable": upstream.status_code >= 500 or upstream.status_code == 429,
                        }
                    },
                )
            try:
                return JSONResponse(status_code=upstream.status_code, content=upstream.json())
            except ValueError:
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": {
                            "code": "invalid_upstream_response",
                            "message": "OpenAI upstream returned a non-JSON response",
                            "type": "provider_error",
                            "retryable": True,
                        }
                    },
                )
        except ProviderUnavailable:
            raise
        except Exception as exc:
            raise ProviderUnavailable("OpenAI request failed") from exc


provider = OpenAIProvider()
