"""CredentialVault V2 — envelope encryption with key lifecycle and transactional store."""
from __future__ import annotations

import base64
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from grok2api.security.redaction import redact
from grok2api.security.vault_v2.crypto import (
    AAD_VERSION,
    DEK_LEN,
    canonical_aad_secret,
    canonical_aad_wrap,
    encrypt,
    decrypt,
    random_bytes,
    wrap_dek,
    unwrap_dek,
)
from grok2api.security.vault_v2.errors import VaultV2ConfigError, VaultV2Denied, VaultV2Error
from grok2api.security.vault_v2.keyring import KeyProvider, SecretFileKeyProvider
from grok2api.store.pg import connection, json_dump, pg_enabled

# Trusted in-process services allowed to reveal
TRUSTED_SERVICES = frozenset({
    "openai_runtime",
    "openai_repository",
    "vault_admin",
    "vault_migration",
    "vault_v2_rewrap",
    "test",
})

_LOCK_KEK_LIFECYCLE = 0x564C5432  # "VLT2"


def vault_v2_enabled() -> bool:
    raw = (os.getenv("FEATURE_VAULT_V2") or os.getenv("OMNIBRIDGE_VAULT_V2") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(data: str) -> bytes:
    try:
        return base64.b64decode(str(data).encode("ascii"), validate=True)
    except Exception:
        raise VaultV2Error("invalid_envelope", "Invalid vault envelope") from None


@dataclass
class SecretMeta:
    id: str
    secret_type: str
    owner_type: str
    owner_id: str
    project_id: str | None
    allowed_purposes: list[str]
    status: str
    kek_id: str
    kek_version: int
    revision: int
    configured: bool = True
    mask: str = "********"

    def __repr__(self) -> str:  # pragma: no cover
        return f"SecretMeta(id={self.id!r}, type={self.secret_type!r}, status={self.status!r})"


class _Plaintext:
    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    @property
    def value(self) -> str:
        return self._value

    def clear(self) -> None:
        self._value = ""

    def __repr__(self) -> str:  # pragma: no cover
        return "Plaintext(***)"


class CredentialVaultV2:
    def __init__(self, provider: KeyProvider, *, active_kek_id: str, active_kek_version: int):
        self._provider = provider
        self._active_kek_id = active_kek_id
        self._active_kek_version = int(active_kek_version)

    # ── store / replace (optionally on external cursor) ────────────────────

    def store(
        self,
        value: str,
        *,
        secret_type: str,
        owner_type: str,
        owner_id: str,
        project_id: str | None = None,
        allowed_purposes: list[str] | None = None,
        actor: str | None = None,
        cur: Any | None = None,
    ) -> str:
        if not isinstance(value, str) or not value:
            raise VaultV2Error("invalid_secret", "Secret value is required")
        secret_id = str(uuid.uuid4())
        purposes = sorted({str(p).strip() for p in (allowed_purposes or []) if str(p).strip()})
        if not purposes:
            raise VaultV2Error("invalid_purpose", "allowed_purposes is required")

        def _do(c: Any) -> None:
            self._require_key_status(c, self._active_kek_id, self._active_kek_version, allow=("active",))
            kek = self._provider.get_kek(self._active_kek_id, self._active_kek_version)
            dek = random_bytes(DEK_LEN)
            aad = canonical_aad_secret(
                secret_id=secret_id, secret_type=secret_type, owner_type=owner_type,
                owner_id=owner_id, project_id=project_id,
            )
            wrap_aad = canonical_aad_wrap(
                secret_id=secret_id, kek_id=self._active_kek_id, kek_version=self._active_kek_version,
            )
            cipher_nonce, ciphertext = encrypt(dek, value.encode("utf-8"), aad)
            wrap_nonce, wrapped = wrap_dek(kek, dek, wrap_aad)
            self._ensure_key_row(c, self._active_kek_id, self._active_kek_version, status="active")
            c.execute(
                """INSERT INTO vault_secrets(
                     id, secret_type, owner_type, owner_id, project_id, allowed_purposes,
                     cipher_algorithm, aad_version, ciphertext, cipher_nonce,
                     wrapped_dek, wrap_nonce, kek_id, kek_version, revision, status,
                     created_by, created_at, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s::jsonb,'AES-256-GCM',%s,%s,%s,%s,%s,%s,%s,1,'active',%s,now(),now())""",
                (
                    secret_id, secret_type, owner_type, owner_id, project_id,
                    json_dump(purposes), AAD_VERSION,
                    _b64(ciphertext), _b64(cipher_nonce), _b64(wrapped), _b64(wrap_nonce),
                    self._active_kek_id, self._active_kek_version, actor,
                ),
            )
            self._audit(c, actor, "vault.store", target_id=secret_id, project_id=project_id, ok=True,
                        detail={"secret_type": secret_type, "owner_type": owner_type, "owner_id": owner_id})

        if cur is not None:
            _do(cur)
        else:
            with connection() as conn:
                with conn.cursor() as c:
                    _do(c)
                conn.commit()
        return f"vault://{secret_id}"

    def replace(self, secret_ref: str, value: str, *, actor: str | None = None, cur: Any | None = None) -> None:
        secret_id = self._parse_ref(secret_ref)
        if not isinstance(value, str) or not value:
            raise VaultV2Error("invalid_secret", "Secret value is required")

        def _do(c: Any) -> None:
            self._require_key_status(c, self._active_kek_id, self._active_kek_version, allow=("active",))
            c.execute(
                "SELECT secret_type, owner_type, owner_id, project_id, status, revision "
                "FROM vault_secrets WHERE id=%s FOR UPDATE",
                (secret_id,),
            )
            row = c.fetchone()
            if not row:
                raise VaultV2Error("not_found", "Secret not found")
            if row[4] != "active":
                raise VaultV2Error("invalid_status", "Secret is not active")
            secret_type, owner_type, owner_id, project_id, _, revision = row
            kek = self._provider.get_kek(self._active_kek_id, self._active_kek_version)
            dek = random_bytes(DEK_LEN)
            aad = canonical_aad_secret(
                secret_id=secret_id, secret_type=secret_type, owner_type=owner_type,
                owner_id=owner_id, project_id=project_id,
            )
            wrap_aad = canonical_aad_wrap(
                secret_id=secret_id, kek_id=self._active_kek_id, kek_version=self._active_kek_version,
            )
            cipher_nonce, ciphertext = encrypt(dek, value.encode("utf-8"), aad)
            wrap_nonce, wrapped = wrap_dek(kek, dek, wrap_aad)
            c.execute(
                """UPDATE vault_secrets SET ciphertext=%s, cipher_nonce=%s, wrapped_dek=%s, wrap_nonce=%s,
                   kek_id=%s, kek_version=%s, revision=%s, rotated_at=now(), updated_at=now()
                   WHERE id=%s AND revision=%s AND status='active'""",
                (
                    _b64(ciphertext), _b64(cipher_nonce), _b64(wrapped), _b64(wrap_nonce),
                    self._active_kek_id, self._active_kek_version, int(revision) + 1, secret_id, revision,
                ),
            )
            if c.rowcount != 1:
                raise VaultV2Error("cas_failed", "Secret replace conflict")
            self._audit(c, actor, "vault.replace", target_id=secret_id, project_id=project_id, ok=True,
                        detail={"revision": int(revision) + 1})

        if cur is not None:
            _do(cur)
        else:
            with connection() as conn:
                with conn.cursor() as c:
                    _do(c)
                conn.commit()

    def disable(self, secret_ref: str, *, actor: str | None = None, cur: Any | None = None) -> None:
        self._set_status(secret_ref, "disabled", actor=actor, action="vault.disable", cur=cur)

    def destroy(self, secret_ref: str, *, actor: str | None = None, cur: Any | None = None) -> None:
        """Destroy secret: status=destroyed and NULL envelope fields (CHECK allows NULL only when destroyed)."""
        secret_id = self._parse_ref(secret_ref)

        def _do(c: Any) -> None:
            c.execute(
                """UPDATE vault_secrets SET status='destroyed',
                   ciphertext=NULL, cipher_nonce=NULL, wrapped_dek=NULL, wrap_nonce=NULL,
                   updated_at=now() WHERE id=%s AND status <> 'destroyed'""",
                (secret_id,),
            )
            if c.rowcount != 1:
                raise VaultV2Error("not_found", "Secret not found")
            self._audit(c, actor, "vault.destroy", target_id=secret_id, ok=True)

        if cur is not None:
            _do(cur)
        else:
            with connection() as conn:
                with conn.cursor() as c:
                    _do(c)
                conn.commit()

    # ── reveal ────────────────────────────────────────────────────────────

    @contextmanager
    def reveal(
        self,
        secret_ref: str,
        *,
        purpose: str,
        project_id: str | None = None,
        actor: str | None = None,
        service: str | None = None,
        expected_owner_type: str | None = None,
        expected_owner_id: str | None = None,
    ) -> Iterator[str]:
        secret_id = self._parse_ref(secret_ref)
        plain: _Plaintext | None = None
        try:
            with connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """SELECT secret_type, owner_type, owner_id, project_id, allowed_purposes, status,
                                  ciphertext, cipher_nonce, wrapped_dek, wrap_nonce, kek_id, kek_version
                             FROM vault_secrets WHERE id=%s""",
                        (secret_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        self._audit(cur, actor, "vault.reveal", target_id=secret_id, project_id=project_id,
                                    ok=False, detail={"reason": "not_found", "purpose": purpose, "service": service})
                        conn.commit()
                        raise VaultV2Denied("not_found")
                    (
                        secret_type, owner_type, owner_id, sec_project, purposes, status,
                        ct_b64, cn_b64, wd_b64, wn_b64, kek_id, kek_version,
                    ) = row
                    purposes_list = purposes if isinstance(purposes, list) else []
                    reason = None
                    if status != "active" or not ct_b64:
                        reason = "inactive"
                    elif service not in TRUSTED_SERVICES:
                        reason = "service"
                    elif purpose not in purposes_list:
                        reason = "purpose"
                    elif sec_project is not None and project_id != sec_project:
                        reason = "project"
                    elif expected_owner_type and expected_owner_type != owner_type:
                        reason = "owner"
                    elif expected_owner_id and expected_owner_id != owner_id:
                        reason = "owner"
                    if reason:
                        self._audit(cur, actor, "vault.reveal", target_id=secret_id, project_id=project_id,
                                    ok=False, detail={"reason": reason, "purpose": purpose, "service": service})
                        conn.commit()
                        raise VaultV2Denied(reason)
                    try:
                        self._require_key_status(cur, str(kek_id), int(kek_version), allow=("active", "decrypt_only"))
                        kek = self._provider.get_kek(str(kek_id), int(kek_version))
                        wrap_aad = canonical_aad_wrap(secret_id=secret_id, kek_id=str(kek_id), kek_version=int(kek_version))
                        dek = unwrap_dek(kek, _unb64(wn_b64), _unb64(wd_b64), wrap_aad)
                        aad = canonical_aad_secret(
                            secret_id=secret_id, secret_type=secret_type, owner_type=owner_type,
                            owner_id=owner_id, project_id=sec_project,
                        )
                        pt = decrypt(dek, _unb64(cn_b64), _unb64(ct_b64), aad).decode("utf-8")
                    except VaultV2Error:
                        self._audit(cur, actor, "vault.reveal", target_id=secret_id, project_id=project_id,
                                    ok=False, detail={"reason": "decrypt_failed", "purpose": purpose, "service": service})
                        conn.commit()
                        raise
                    self._audit(cur, actor, "vault.reveal", target_id=secret_id, project_id=project_id,
                                ok=True, detail={"purpose": purpose, "service": service})
                conn.commit()
            plain = _Plaintext(pt)
            yield plain.value
        finally:
            if plain is not None:
                plain.clear()

    # ── metadata ──────────────────────────────────────────────────────────

    def get_meta(self, secret_ref: str) -> SecretMeta | None:
        secret_id = self._parse_ref(secret_ref)
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, secret_type, owner_type, owner_id, project_id, allowed_purposes, status,
                              kek_id, kek_version, revision FROM vault_secrets WHERE id=%s""",
                    (secret_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        purposes = row[5] if isinstance(row[5], list) else []
        return SecretMeta(
            id=str(row[0]), secret_type=str(row[1]), owner_type=str(row[2]), owner_id=str(row[3]),
            project_id=row[4], allowed_purposes=list(purposes), status=str(row[6]),
            kek_id=str(row[7]), kek_version=int(row[8]), revision=int(row[9]),
        )

    def list_meta(self, *, project_id: str | None = None, project_ids: list[str] | None = None, limit: int = 100) -> list[SecretMeta]:
        with connection() as conn:
            with conn.cursor() as cur:
                if project_ids is not None:
                    if not project_ids:
                        return []
                    cur.execute(
                        """SELECT id, secret_type, owner_type, owner_id, project_id, allowed_purposes, status,
                                  kek_id, kek_version, revision FROM vault_secrets
                           WHERE status <> 'destroyed' AND project_id = ANY(%s)
                           ORDER BY created_at DESC LIMIT %s""",
                        (list(project_ids), min(int(limit), 500)),
                    )
                elif project_id is None:
                    cur.execute(
                        """SELECT id, secret_type, owner_type, owner_id, project_id, allowed_purposes, status,
                                  kek_id, kek_version, revision FROM vault_secrets
                           WHERE status <> 'destroyed' ORDER BY created_at DESC LIMIT %s""",
                        (min(int(limit), 500),),
                    )
                else:
                    cur.execute(
                        """SELECT id, secret_type, owner_type, owner_id, project_id, allowed_purposes, status,
                                  kek_id, kek_version, revision FROM vault_secrets
                           WHERE status <> 'destroyed' AND project_id=%s ORDER BY created_at DESC LIMIT %s""",
                        (project_id, min(int(limit), 500)),
                    )
                rows = cur.fetchall()
        out: list[SecretMeta] = []
        for row in rows:
            purposes = row[5] if isinstance(row[5], list) else []
            out.append(SecretMeta(
                id=str(row[0]), secret_type=str(row[1]), owner_type=str(row[2]), owner_id=str(row[3]),
                project_id=row[4], allowed_purposes=list(purposes), status=str(row[6]),
                kek_id=str(row[7]), kek_version=int(row[8]), revision=int(row[9]),
            ))
        return out

    def list_keys(self) -> list[dict[str, Any]]:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT kek_id, kek_version, provider, status, algorithm, created_at "
                    "FROM vault_key_versions ORDER BY kek_id, kek_version"
                )
                rows = cur.fetchall()
        return [{"kek_id": r[0], "kek_version": r[1], "provider": r[2], "status": r[3], "algorithm": r[4]} for r in rows]

    # ── KEK lifecycle ─────────────────────────────────────────────────────

    def activate_key(self, kek_id: str, version: int, *, actor: str | None = None) -> None:
        """Activate a registered key. Allowed from missing-row (insert) or decrypt_only only.

        Memory active pointer is updated only after successful commit.
        """
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEK_LIFECYCLE,))
                self._provider.get_kek(kek_id, int(version))
                cur.execute(
                    "SELECT status FROM vault_key_versions WHERE kek_id=%s AND kek_version=%s FOR UPDATE",
                    (kek_id, int(version)),
                )
                row = cur.fetchone()
                if row is None:
                    # New registration as active is allowed only via explicit activate
                    pass
                else:
                    status = str(row[0])
                    if status == "revoked":
                        raise VaultV2Error("revoked", "Cannot activate revoked key")
                    if status == "retired":
                        raise VaultV2Error("invalid_status", "Cannot activate retired key")
                    if status not in ("active", "decrypt_only"):
                        raise VaultV2Error("invalid_status", "Invalid key status for activate")
                # Demote other actives then set this active
                cur.execute(
                    """UPDATE vault_key_versions SET status='decrypt_only'
                       WHERE status='active' AND NOT (kek_id=%s AND kek_version=%s)""",
                    (kek_id, int(version)),
                )
                cur.execute(
                    """INSERT INTO vault_key_versions(kek_id, kek_version, provider, status, algorithm, created_at, activated_at)
                       VALUES (%s,%s,'secret_file','active','AES-256-GCM',now(),now())
                       ON CONFLICT (kek_id, kek_version) DO UPDATE SET
                         status='active',
                         activated_at=COALESCE(vault_key_versions.activated_at, now())""",
                    (kek_id, int(version)),
                )
                self._audit(cur, actor, "vault.key.activate", target_id=f"{kek_id}:{version}", ok=True)
            conn.commit()
        # Only after commit
        self._active_kek_id = kek_id
        self._active_kek_version = int(version)

    def mark_decrypt_only(self, kek_id: str, version: int, *, actor: str | None = None) -> None:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEK_LIFECYCLE,))
                cur.execute(
                    "UPDATE vault_key_versions SET status='decrypt_only' "
                    "WHERE kek_id=%s AND kek_version=%s AND status IN ('active','decrypt_only')",
                    (kek_id, int(version)),
                )
                if cur.rowcount != 1:
                    raise VaultV2Error("not_found", "Key version not found")
                self._audit(cur, actor, "vault.key.decrypt_only", target_id=f"{kek_id}:{version}", ok=True)
            conn.commit()

    def retire_key(self, kek_id: str, version: int, *, actor: str | None = None) -> None:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEK_LIFECYCLE,))
                refs = self._count_secret_refs(cur, kek_id, int(version))
                if refs > 0:
                    raise VaultV2Error("refs_remain", "Cannot retire key with secret references")
                cur.execute(
                    "UPDATE vault_key_versions SET status='retired', retired_at=now() "
                    "WHERE kek_id=%s AND kek_version=%s AND status IN ('decrypt_only','retired')",
                    (kek_id, int(version)),
                )
                if cur.rowcount != 1:
                    raise VaultV2Error("invalid_status", "Key must be decrypt_only before retire")
                self._audit(cur, actor, "vault.key.retire", target_id=f"{kek_id}:{version}", ok=True)
            conn.commit()

    def revoke_key(self, kek_id: str, version: int, *, actor: str | None = None) -> None:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEK_LIFECYCLE,))
                refs = self._count_secret_refs(cur, kek_id, int(version))
                if refs > 0:
                    raise VaultV2Error("refs_remain", "Cannot revoke key with secret references")
                cur.execute(
                    "UPDATE vault_key_versions SET status='revoked', retired_at=COALESCE(retired_at, now()) "
                    "WHERE kek_id=%s AND kek_version=%s",
                    (kek_id, int(version)),
                )
                if cur.rowcount != 1:
                    raise VaultV2Error("not_found", "Key version not found")
                self._audit(cur, actor, "vault.key.revoke", target_id=f"{kek_id}:{version}", ok=True)
            conn.commit()

    # ── rewrap ────────────────────────────────────────────────────────────

    def rewrap_batch(
        self,
        *,
        target_kek_id: str | None = None,
        target_kek_version: int | None = None,
        batch_size: int = 50,
        dry_run: bool = False,
        actor: str | None = None,
    ) -> dict[str, int]:
        tid = target_kek_id or self._active_kek_id
        tver = int(target_kek_version or self._active_kek_version)
        # Validate target is active for encrypt/wrap
        with connection() as conn:
            with conn.cursor() as cur:
                if not dry_run:
                    self._require_key_status(cur, tid, tver, allow=("active",))
                self._provider.get_kek(tid, tver)
                target_kek = self._provider.get_kek(tid, tver)
                scanned = updated = skipped = failed = 0
                if dry_run:
                    # Zero writes: plain SELECT, no audit, no status updates
                    cur.execute(
                        """SELECT id, wrapped_dek, wrap_nonce, kek_id, kek_version
                             FROM vault_secrets
                            WHERE status='active' AND (kek_id <> %s OR kek_version <> %s)
                            ORDER BY id LIMIT %s""",
                        (tid, tver, max(1, min(int(batch_size), 500))),
                    )
                    rows = cur.fetchall()
                    for row in rows:
                        scanned += 1
                        sid, wd, wn, kid, kver = row
                        try:
                            self._require_key_status(cur, str(kid), int(kver), allow=("active", "decrypt_only"))
                            old_kek = self._provider.get_kek(str(kid), int(kver))
                            wrap_aad_old = canonical_aad_wrap(secret_id=str(sid), kek_id=str(kid), kek_version=int(kver))
                            unwrap_dek(old_kek, _unb64(wn), _unb64(wd), wrap_aad_old)
                            updated += 1  # would-update
                        except Exception:
                            failed += 1
                    # explicitly no commit of writes; connection may autocommit nothing
                    return {
                        "scanned": scanned, "updated": 0, "would_update": updated,
                        "skipped": skipped, "failed": failed, "dry_run": 1,
                        "incomplete": 1 if failed else 0,
                    }

                self._ensure_key_row(cur, tid, tver, status="active")
                cur.execute(
                    """SELECT id, wrapped_dek, wrap_nonce, kek_id, kek_version, revision, ciphertext, cipher_nonce
                         FROM vault_secrets
                        WHERE status='active' AND (kek_id <> %s OR kek_version <> %s)
                        ORDER BY id FOR UPDATE SKIP LOCKED LIMIT %s""",
                    (tid, tver, max(1, min(int(batch_size), 500))),
                )
                rows = cur.fetchall()
                for row in rows:
                    scanned += 1
                    sid, wd, wn, kid, kver, rev, ct, cn = row
                    try:
                        self._require_key_status(cur, str(kid), int(kver), allow=("active", "decrypt_only"))
                        old_kek = self._provider.get_kek(str(kid), int(kver))
                        wrap_aad_old = canonical_aad_wrap(secret_id=str(sid), kek_id=str(kid), kek_version=int(kver))
                        dek = unwrap_dek(old_kek, _unb64(wn), _unb64(wd), wrap_aad_old)
                        wrap_aad_new = canonical_aad_wrap(secret_id=str(sid), kek_id=tid, kek_version=tver)
                        new_wn, new_wd = wrap_dek(target_kek, dek, wrap_aad_new)
                    except Exception:
                        failed += 1
                        continue
                    cur.execute(
                        """UPDATE vault_secrets SET wrapped_dek=%s, wrap_nonce=%s, kek_id=%s, kek_version=%s,
                           revision=revision+1, updated_at=now()
                           WHERE id=%s AND revision=%s AND ciphertext=%s AND cipher_nonce=%s""",
                        (_b64(new_wd), _b64(new_wn), tid, tver, sid, rev, ct, cn),
                    )
                    if cur.rowcount == 1:
                        updated += 1
                    else:
                        skipped += 1
                self._audit(
                    cur, actor, "vault.rewrap", ok=failed == 0,
                    detail={"scanned": scanned, "updated": updated, "skipped": skipped, "failed": failed, "target": f"{tid}:{tver}"},
                )
            conn.commit()
        return {
            "scanned": scanned, "updated": updated, "skipped": skipped, "failed": failed,
            "dry_run": 0, "incomplete": 1 if failed else 0,
        }

    def ensure_active_key_registered(self) -> None:
        """Bootstrap active key only when vault_key_versions is completely empty.

        If any rows exist (including decrypt_only/retired/revoked), do not write;
        require the configured key to already be active or fail closed.
        """
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEK_LIFECYCLE,))
                cur.execute("SELECT count(*) FROM vault_key_versions")
                total = int(cur.fetchone()[0] or 0)
                if total == 0:
                    # Fresh install: register configured key as the sole active
                    self._provider.get_kek(self._active_kek_id, self._active_kek_version)
                    cur.execute(
                        """INSERT INTO vault_key_versions(kek_id, kek_version, provider, status, algorithm, created_at, activated_at)
                           VALUES (%s,%s,'secret_file','active','AES-256-GCM',now(),now())""",
                        (self._active_kek_id, self._active_kek_version),
                    )
                    self._audit(
                        cur, "system", "vault.key.bootstrap",
                        target_id=f"{self._active_kek_id}:{self._active_kek_version}", ok=True,
                    )
                else:
                    cur.execute(
                        "SELECT status FROM vault_key_versions WHERE kek_id=%s AND kek_version=%s",
                        (self._active_kek_id, self._active_kek_version),
                    )
                    row = cur.fetchone()
                    if not row:
                        raise VaultV2ConfigError("Configured KEK is not registered")
                    if row[0] != "active":
                        raise VaultV2ConfigError("Configured active KEK is not active")
            conn.commit()

    # ── internals ─────────────────────────────────────────────────────────

    def _count_secret_refs(self, cur: Any, kek_id: str, version: int) -> int:
        cur.execute(
            "SELECT count(*) FROM vault_secrets WHERE kek_id=%s AND kek_version=%s AND status <> 'destroyed'",
            (kek_id, version),
        )
        return int(cur.fetchone()[0] or 0)

    def _require_key_status(self, cur: Any, kek_id: str, version: int, *, allow: tuple[str, ...]) -> str:
        cur.execute(
            "SELECT status FROM vault_key_versions WHERE kek_id=%s AND kek_version=%s",
            (kek_id, int(version)),
        )
        row = cur.fetchone()
        if not row:
            raise VaultV2Error("key_missing", "Vault key version is not registered")
        status = str(row[0])
        if status not in allow:
            raise VaultV2Error("key_status", f"Vault key status {status} is not allowed")
        if status in ("retired", "revoked"):
            raise VaultV2Error("key_status", "Vault key is not usable")
        return status

    def _set_status(self, secret_ref: str, status: str, *, actor: str | None, action: str, cur: Any | None = None) -> None:
        secret_id = self._parse_ref(secret_ref)

        def _do(c: Any) -> None:
            c.execute(
                "UPDATE vault_secrets SET status=%s, updated_at=now() WHERE id=%s AND status='active'",
                (status, secret_id),
            )
            if c.rowcount != 1:
                raise VaultV2Error("not_found", "Secret not found")
            self._audit(c, actor, action, target_id=secret_id, ok=True)

        if cur is not None:
            _do(cur)
        else:
            with connection() as conn:
                with conn.cursor() as c:
                    _do(c)
                conn.commit()

    def _ensure_key_row(self, cur: Any, kek_id: str, version: int, *, status: str) -> None:
        if status == "active":
            cur.execute(
                """UPDATE vault_key_versions SET status='decrypt_only'
                   WHERE status='active' AND NOT (kek_id=%s AND kek_version=%s)""",
                (kek_id, version),
            )
        cur.execute(
            """INSERT INTO vault_key_versions(kek_id, kek_version, provider, status, algorithm, created_at, activated_at)
               VALUES (%s,%s,'secret_file',%s,'AES-256-GCM',now(),now())
               ON CONFLICT (kek_id, kek_version) DO UPDATE SET
                 status=CASE WHEN vault_key_versions.status='revoked' THEN vault_key_versions.status ELSE EXCLUDED.status END,
                 activated_at=COALESCE(vault_key_versions.activated_at, now())""",
            (kek_id, version, status),
        )

    def _audit(
        self, cur: Any, actor: str | None, action: str, *,
        target_id: str | None = None, project_id: str | None = None, ok: bool = True,
        detail: dict[str, Any] | None = None,
    ) -> None:
        payload = json_dump(redact(detail or {}))
        cur.execute(
            """INSERT INTO audit_events(actor_user_id, action, target_type, target_id, project_id, ok, detail)
               VALUES (%s,%s,'vault_secret',%s,%s,%s,%s::jsonb)""",
            (actor, action[:120], target_id, project_id, ok, payload),
        )

    @staticmethod
    def _parse_ref(secret_ref: str) -> str:
        ref = str(secret_ref or "").strip()
        if ref.startswith("vault://"):
            ref = ref[len("vault://"):]
        try:
            return str(uuid.UUID(ref))
        except Exception:
            raise VaultV2Error("invalid_ref", "Invalid secret reference") from None


_lock = threading.Lock()
_vault: CredentialVaultV2 | None = None


def get_vault() -> CredentialVaultV2:
    global _vault
    if not vault_v2_enabled():
        raise VaultV2ConfigError("Vault V2 is disabled")
    if not pg_enabled():
        raise VaultV2ConfigError("PostgreSQL is required for Vault V2")
    with _lock:
        if _vault is not None:
            return _vault
        path = (os.getenv("OMNIBRIDGE_VAULT_KEYRING_FILE") or os.getenv("GROK2API_VAULT_KEYRING_FILE") or "").strip()
        if not path:
            raise VaultV2ConfigError("OMNIBRIDGE_VAULT_KEYRING_FILE is required")
        provider = SecretFileKeyProvider(path)
        kid = (os.getenv("OMNIBRIDGE_VAULT_ACTIVE_KEK_ID") or "local").strip() or "local"
        try:
            kver = int(os.getenv("OMNIBRIDGE_VAULT_ACTIVE_KEK_VERSION") or "1")
        except ValueError:
            raise VaultV2ConfigError("Invalid OMNIBRIDGE_VAULT_ACTIVE_KEK_VERSION") from None
        provider.get_kek(kid, kver)
        vault = CredentialVaultV2(provider, active_kek_id=kid, active_kek_version=kver)
        # Zero-write validation when keys already exist; only empty table bootstraps
        vault.ensure_active_key_registered()
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM vault_key_versions WHERE kek_id=%s AND kek_version=%s",
                    (kid, kver),
                )
                row = cur.fetchone()
                if not row:
                    raise VaultV2ConfigError("Configured active KEK is not registered")
                if row[0] != "active":
                    raise VaultV2ConfigError("Configured active KEK is not active")
        _vault = vault
        return _vault


def reset_vault_for_tests() -> None:
    global _vault
    with _lock:
        _vault = None
