# Credential Vault V2 Design

## Status
Implemented for Phase 1.2. Feature flag `FEATURE_VAULT_V2` defaults off.

## Trust boundary
- KEK bytes exist only in process memory after loading from Docker/K8s secret file (or test temp keyring).
- PostgreSQL stores: secret metadata, ciphertext, nonces, wrapped DEKs, KEK metadata — never KEK bytes.
- API responses expose only metadata/configured/mask; never plaintext, ciphertext, wrapped DEK, or full secret refs by default.
- Reveal is in-process only via context manager with purpose/project authorization.

## Threat model (summary)
| Threat | Mitigation |
|---|---|
| DB dump | Envelope encryption; DEKs wrapped by KEK outside DB |
| Log/API leakage | Redaction; fail-closed stable errors; no reveal HTTP endpoint |
| Wrong purpose/project | AAD + purpose allowlist + project binding |
| Key loss | Explicit keyring; fail closed; rewrap before retire |
| Concurrent rewrap corruption | CAS on kek version/revision + SKIP LOCKED batches |
| Legacy regression | Flag off keeps Fernet path |

## Algorithms
- Secret encryption: AES-256-GCM, 96-bit random nonce, AAD v1.
- DEK wrap: AES-256-GCM with independent 96-bit nonce, wrap AAD includes KEK id/version.
- DEK: 32 random bytes per secret version.
- Local KEK: exactly 32 random bytes, base64 in keyring file. **Not** SHA256(passphrase).

### AAD v1 (canonical JSON, sorted keys, no whitespace)
Secret AAD:
```json
{"aid":1,"oid":"<owner_id>","ot":"<owner_type>","pid":"<project_id|null>","sid":"<secret_id>","st":"<secret_type>"}
```
Wrap AAD:
```json
{"aid":1,"kid":"<kek_id>","kv":<kek_version>,"sid":"<secret_id>"}
```

## Tables
### vault_key_versions
PK `(kek_id, kek_version)`. Status: `active|decrypt_only|retired|revoked`.
Partial unique index: at most one `status='active'` encryption key.

### vault_secrets
Opaque id, type, owner, project, allowed_purposes, cipher fields, wrap fields, kek binding, revision, status.

### provider_account_tokens
Additive: `access_secret_ref`, `refresh_secret_ref` (nullable TEXT). Legacy ciphertext columns retained.

## KeyProvider
```python
class KeyProvider(Protocol):
    def get_kek(self, kek_id: str, version: int) -> bytes: ...
```
`SecretFileKeyProvider` loads JSON keyring:
```json
{"keys":[{"id":"local","version":1,"material_b64":"...32 bytes b64..."}]}
```

## Lifecycle
- store → active secret + audit
- reveal(purpose, project, actor) → authorize → decrypt → audit success/deny
- replace → new DEK/ciphertext, revision+1
- disable / destroy
- rewrap: unwrap DEK with old KEK, wrap with active KEK; ciphertext unchanged

## Feature flag
`FEATURE_VAULT_V2=0` default. Off path: existing Fernet seal/reveal unchanged.

## Runtime limitation
Python cannot securely zeroize `str`. Plaintext lifetime is minimized; no claim of secure wipe.
