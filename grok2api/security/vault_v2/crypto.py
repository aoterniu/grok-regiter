"""AES-256-GCM envelope primitives for Vault V2."""
from __future__ import annotations

import json
import os
import secrets
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from grok2api.security.vault_v2.errors import VaultV2Error

AAD_VERSION = 1
NONCE_LEN = 12
DEK_LEN = 32
KEK_LEN = 32


def random_bytes(n: int) -> bytes:
    return secrets.token_bytes(n)


def canonical_aad_secret(
    *,
    secret_id: str,
    secret_type: str,
    owner_type: str,
    owner_id: str,
    project_id: str | None,
) -> bytes:
    payload = {
        "aid": AAD_VERSION,
        "oid": owner_id,
        "ot": owner_type,
        "pid": project_id,
        "sid": secret_id,
        "st": secret_type,
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def canonical_aad_wrap(*, secret_id: str, kek_id: str, kek_version: int) -> bytes:
    payload = {
        "aid": AAD_VERSION,
        "kid": kek_id,
        "kv": int(kek_version),
        "sid": secret_id,
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def encrypt(key: bytes, plaintext: bytes, aad: bytes) -> tuple[bytes, bytes]:
    if len(key) != 32:
        raise VaultV2Error("invalid_key", "Invalid encryption key length")
    nonce = random_bytes(NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return nonce, ct


def decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    if len(key) != 32 or len(nonce) != NONCE_LEN:
        raise VaultV2Error("decrypt_failed", "Decryption failed")
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise VaultV2Error("decrypt_failed", "Decryption failed") from None


def wrap_dek(kek: bytes, dek: bytes, aad: bytes) -> tuple[bytes, bytes]:
    return encrypt(kek, dek, aad)


def unwrap_dek(kek: bytes, wrap_nonce: bytes, wrapped: bytes, aad: bytes) -> bytes:
    return decrypt(kek, wrap_nonce, wrapped, aad)
