"""Credential Vault V2 — envelope encryption (AES-256-GCM + per-secret DEK)."""
from __future__ import annotations

from grok2api.security.vault_v2.errors import VaultV2Error, VaultV2Denied, VaultV2ConfigError
from grok2api.security.vault_v2.vault import CredentialVaultV2, get_vault, vault_v2_enabled, reset_vault_for_tests

__all__ = [
    "CredentialVaultV2",
    "VaultV2Error",
    "VaultV2Denied",
    "VaultV2ConfigError",
    "get_vault",
    "vault_v2_enabled",
    "reset_vault_for_tests",
]
