"""Redaction shared by provider, workflow and admin boundaries."""
from __future__ import annotations

from typing import Any

_SECRET_KEYS = frozenset({
    "access_token", "refresh_token", "token", "authorization", "cookie", "cookies",
    "password", "client_secret", "imap_password", "proxy", "proxy_url", "api_key",
    "secret", "set-cookie",
})


def mask(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "********"
    return f"{text[:4]}…{text[-4:]}"


def redact(value: Any) -> Any:
    """Return a JSON-safe deep copy without secret material."""
    if isinstance(value, dict):
        return {
            str(k): (mask(v) if str(k).lower().replace("-", "_") in _SECRET_KEYS else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return [redact(item) for item in value]
    return value
