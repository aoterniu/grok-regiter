"""Vault V2 errors — never embed plaintext, keys, or ciphertext."""
from __future__ import annotations


class VaultV2Error(RuntimeError):
    def __init__(self, code: str = "vault_error", message: str = "Vault operation failed"):
        self.code = code
        super().__init__(message)

    def __repr__(self) -> str:  # pragma: no cover
        return f"VaultV2Error(code={self.code!r})"


class VaultV2ConfigError(VaultV2Error):
    def __init__(self, message: str = "Vault is not configured"):
        super().__init__(code="vault_config", message=message)


class VaultV2Denied(VaultV2Error):
    def __init__(self, reason: str = "denied"):
        self.reason = reason
        super().__init__(code="vault_denied", message="Vault access denied")
