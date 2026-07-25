"""Shared outbound URL validation for browser/search/captcha providers."""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


class UnsafeURLError(ValueError):
    pass


def validate_public_http_url(value: str) -> str:
    """Validate scheme/host and reject private, loopback and rebinding targets."""
    parsed = urlparse((value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise UnsafeURLError("URL must use http(s) and include a hostname")
    if parsed.username or parsed.password:
        raise UnsafeURLError("URL userinfo is not allowed")
    host = parsed.hostname.rstrip(".")
    if host.lower() == "localhost":
        raise UnsafeURLError("localhost is not allowed")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise UnsafeURLError("URL hostname cannot be resolved") from exc
    if not addresses:
        raise UnsafeURLError("URL hostname has no addresses")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise UnsafeURLError("URL resolves to a non-public address")
    return parsed.geturl()
