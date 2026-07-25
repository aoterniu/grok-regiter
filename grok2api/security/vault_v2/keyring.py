"""Secret-file KeyProvider for Vault V2 KEKs."""
from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass
from typing import Protocol

from grok2api.security.vault_v2.crypto import KEK_LEN
from grok2api.security.vault_v2.errors import VaultV2ConfigError

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class KeyProvider(Protocol):
    def get_kek(self, kek_id: str, version: int) -> bytes: ...


@dataclass(frozen=True)
class _KeyEntry:
    kek_id: str
    version: int
    material: bytes


class SecretFileKeyProvider:
    """Load KEKs from a JSON keyring file (Docker Secret compatible)."""

    def __init__(self, path: str):
        self._path = path
        self._keys = self._load(path)

    @staticmethod
    def _load(path: str) -> dict[tuple[str, int], bytes]:
        if not path or not os.path.isfile(path):
            raise VaultV2ConfigError("Vault keyring file is missing")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as exc:
            raise VaultV2ConfigError("Vault keyring file cannot be read") from None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise VaultV2ConfigError("Vault keyring is not valid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise VaultV2ConfigError("Vault keyring format is invalid")
        out: dict[tuple[str, int], bytes] = {}
        for item in data["keys"]:
            if not isinstance(item, dict):
                raise VaultV2ConfigError("Vault keyring entry is invalid")
            kid = str(item.get("id") or "").strip()
            if not _ID_RE.match(kid):
                raise VaultV2ConfigError("Vault key id is invalid")
            try:
                ver = int(item.get("version"))
            except (TypeError, ValueError):
                raise VaultV2ConfigError("Vault key version is invalid") from None
            if ver < 1:
                raise VaultV2ConfigError("Vault key version is invalid")
            b64 = str(item.get("material_b64") or "").strip()
            if not b64:
                raise VaultV2ConfigError("Vault key material is missing")
            try:
                material = base64.b64decode(b64, validate=True)
            except Exception:
                raise VaultV2ConfigError("Vault key material is not valid base64") from None
            if len(material) != KEK_LEN:
                raise VaultV2ConfigError("Vault key material must be 32 bytes")
            key = (kid, ver)
            if key in out:
                raise VaultV2ConfigError("Vault keyring has duplicate key versions")
            out[key] = material
        if not out:
            raise VaultV2ConfigError("Vault keyring has no keys")
        return out

    def get_kek(self, kek_id: str, version: int) -> bytes:
        material = self._keys.get((kek_id, int(version)))
        if material is None:
            raise VaultV2ConfigError("Vault key version is not available")
        return material

    def list_keys(self) -> list[tuple[str, int]]:
        return sorted(self._keys.keys())


def write_temp_keyring(path: str, *, kek_id: str = "local", version: int = 1, material: bytes | None = None) -> bytes:
    """Test helper: write a valid keyring and return the KEK material."""
    from grok2api.security.vault_v2.crypto import random_bytes

    mat = material or random_bytes(KEK_LEN)
    payload = {
        "keys": [
            {
                "id": kek_id,
                "version": version,
                "material_b64": base64.b64encode(mat).decode("ascii"),
            }
        ]
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.chmod(path, 0o600)
    return mat
