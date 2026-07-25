"""HTTP contract client for the isolated OhMyCaptcha sidecar.

It deliberately does not import upstream sidecar code or expose captcha tokens
in persisted state/logs. Registration policy wiring can select this provider
once its sidecar is deployed.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any

import httpx

from grok2api.security.ssrf import validate_public_http_url


@dataclass(frozen=True)
class CaptchaResult:
    task_id: str
    token: str
    provider: str = "ohmycaptcha_local"
    proxy_alignment: bool = False  # upstream baseline has no request-proxy support


class OhMyCaptchaProvider:
    name = "ohmycaptcha_local"

    def __init__(self, base_url: str | None = None, client_key: str | None = None) -> None:
        self.base_url = (base_url or os.getenv("OMNIBRIDGE_OHMYCAPTCHA_URL") or "http://ohmycaptcha:8000").rstrip("/")
        self.client_key = client_key or os.getenv("OMNIBRIDGE_OHMYCAPTCHA_CLIENT_KEY") or ""

    async def health(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(f"{self.base_url}/api/v1/health")
        if response.status_code >= 400:
            return {"ok": False, "provider": self.name, "status_code": response.status_code}
        try:
            data = response.json()
        except ValueError:
            data = {}
        return {"ok": bool(data.get("ok", True)), "provider": self.name, "proxy_alignment": False}

    async def solve(self, *, website_url: str, sitekey: str, action: str | None = None, cdata: str | None = None, proxy: str | None = None, timeout: float = 120.0) -> CaptchaResult:
        if not self.client_key:
            raise RuntimeError("OhMyCaptcha client key is not configured")
        # The task's page URL is untrusted input. The sidecar is on an internal
        # network, so accepting private targets here would be an SSRF primitive.
        safe_url = validate_public_http_url(website_url)
        task: dict[str, Any] = {"type": "TurnstileTaskProxyless", "websiteURL": safe_url, "websiteKey": sitekey}
        if action: task["action"] = action
        if cdata: task["data"] = cdata
        # Do not pretend proxy affinity works before the sidecar patch lands.
        # In particular, never forward credentials to an upstream that does not
        # implement request-level BrowserContext proxy binding.
        _ = proxy
        async with httpx.AsyncClient(timeout=20.0) as client:
            created = (await client.post(f"{self.base_url}/createTask", json={"clientKey": self.client_key, "task": task})).json()
            task_id = str(created.get("taskId") or "")
            if not task_id or created.get("errorId") not in (None, 0):
                raise RuntimeError("OhMyCaptcha createTask failed")
            deadline = asyncio.get_running_loop().time() + max(1.0, timeout)
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(1.0)
                result = (await client.post(f"{self.base_url}/getTaskResult", json={"clientKey": self.client_key, "taskId": task_id})).json()
                if result.get("status") != "ready":
                    continue
                token = str((result.get("solution") or {}).get("token") or "")
                if token:
                    return CaptchaResult(task_id=task_id, token=token)
        raise TimeoutError("OhMyCaptcha solve timed out")
