from __future__ import annotations

import socket
import unittest
from unittest.mock import patch

from grok2api.security.ssrf import UnsafeURLError, validate_public_http_url


def addr(ip: str):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]


class SSRFValidationTests(unittest.TestCase):
    def test_public_https_url_is_accepted(self) -> None:
        with patch("grok2api.security.ssrf.socket.getaddrinfo", return_value=addr("8.8.8.8")):
            self.assertEqual(validate_public_http_url("https://example.com/path"), "https://example.com/path")

    def test_private_and_mixed_dns_answers_are_rejected(self) -> None:
        with patch("grok2api.security.ssrf.socket.getaddrinfo", return_value=addr("127.0.0.1")):
            with self.assertRaises(UnsafeURLError):
                validate_public_http_url("http://example.com")
        with patch("grok2api.security.ssrf.socket.getaddrinfo", return_value=addr("8.8.8.8") + addr("10.0.0.9")):
            with self.assertRaises(UnsafeURLError):
                validate_public_http_url("https://example.com")

    def test_userinfo_and_non_http_schemes_are_rejected(self) -> None:
        with self.assertRaises(UnsafeURLError):
            validate_public_http_url("file:///etc/passwd")
        with self.assertRaises(UnsafeURLError):
            validate_public_http_url("https://user:pass@example.com")
