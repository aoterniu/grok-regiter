#!/usr/bin/env python3
"""Explicit legacy Fernet OpenAI tokens -> Vault V2 migration.

Candidate set is driven by remaining legacy ciphertext (not missing refs):

  WHERE access_ciphertext IS NOT NULL OR refresh_ciphertext IS NOT NULL

Per-row protocol with FOR UPDATE SKIP LOCKED on the real processing txn:

Phase A (txn 1):
  claim row; for each side with legacy + missing ref create ref; keep legacy; commit.

Phase B (txn 2):
  re-lock; verify every present legacy side (reveal == legacy_reveal);
  if --delete-legacy and all sides OK: clear ciphertext; commit.
  on verify failure: leave refs + legacy so the next run can re-scan.

Within a single process, each account_id is claimed at most once (failed rows are
not re-claimed in a tight loop). Concurrent workers are safe via SKIP LOCKED.
Dry-run is zero-write. Idempotent re-runs do not create duplicate refs.
Output never includes plaintext, ciphertext, or full refs.
"""
from __future__ import annotations

import argparse
import os
import sys


def _flag_enabled(name: str) -> bool:
    return (os.getenv(name) or "0").strip().lower() in {"1", "true", "yes", "on"}


def stage_refs(cur, vault, legacy_reveal, account_id) -> str:
    """Create missing refs for legacy sides. Returns 'staged'|'skipped'."""
    cur.execute(
        """SELECT access_ciphertext, refresh_ciphertext, access_secret_ref, refresh_secret_ref
             FROM provider_account_tokens WHERE account_id=%s FOR UPDATE""",
        (account_id,),
    )
    row = cur.fetchone()
    if not row:
        return "skipped"
    access_ct, refresh_ct, access_ref, refresh_ref = row
    if access_ct is None and refresh_ct is None:
        return "skipped"

    new_access_ref = access_ref
    new_refresh_ref = refresh_ref
    created = False
    if access_ct is not None and not access_ref:
        plain = legacy_reveal(access_ct)
        if not plain:
            raise RuntimeError("empty legacy access")
        new_access_ref = vault.store(
            plain,
            secret_type="openai_access_token",
            owner_type="provider_account",
            owner_id=str(account_id),
            allowed_purposes=["upstream_request", "token_refresh"],
            actor="vault_migration",
            cur=cur,
        )
        created = True
    if refresh_ct is not None and not refresh_ref:
        plain = legacy_reveal(refresh_ct)
        if not plain:
            raise RuntimeError("empty legacy refresh")
        new_refresh_ref = vault.store(
            plain,
            secret_type="openai_refresh_token",
            owner_type="provider_account",
            owner_id=str(account_id),
            allowed_purposes=["upstream_request", "token_refresh"],
            actor="vault_migration",
            cur=cur,
        )
        created = True

    if created:
        cur.execute(
            """UPDATE provider_account_tokens
                  SET access_secret_ref=COALESCE(%s, access_secret_ref),
                      refresh_secret_ref=COALESCE(%s, refresh_secret_ref),
                      key_id='vault-v2', updated_at=now()
                WHERE account_id=%s""",
            (new_access_ref, new_refresh_ref, account_id),
        )
    return "staged"


def verify_and_maybe_delete(
    cur,
    vault,
    legacy_reveal,
    account_id,
    *,
    delete_legacy: bool,
    force_verify_fail: bool = False,
) -> str:
    """Verify every present legacy side; optionally clear ciphertext."""
    cur.execute(
        """SELECT access_ciphertext, refresh_ciphertext, access_secret_ref, refresh_secret_ref
             FROM provider_account_tokens WHERE account_id=%s FOR UPDATE""",
        (account_id,),
    )
    row = cur.fetchone()
    if not row:
        return "skipped"
    access_ct, refresh_ct, access_ref, refresh_ref = row
    if access_ct is None and refresh_ct is None:
        return "skipped"

    if force_verify_fail:
        raise RuntimeError("injected verify failure")

    if access_ct is not None:
        if not access_ref:
            raise RuntimeError("access legacy present without ref")
        expected = legacy_reveal(access_ct)
        with vault.reveal(
            access_ref,
            purpose="upstream_request",
            actor="vault_migration",
            service="vault_migration",
            expected_owner_type="provider_account",
            expected_owner_id=str(account_id),
        ) as v:
            if v != expected:
                raise RuntimeError("access reveal mismatch")

    if refresh_ct is not None:
        if not refresh_ref:
            raise RuntimeError("refresh legacy present without ref")
        expected = legacy_reveal(refresh_ct)
        with vault.reveal(
            refresh_ref,
            purpose="token_refresh",
            actor="vault_migration",
            service="vault_migration",
            expected_owner_type="provider_account",
            expected_owner_id=str(account_id),
        ) as v:
            if v != expected:
                raise RuntimeError("refresh reveal mismatch")

    if delete_legacy:
        # Per-side: clear any legacy ciphertext whose side verified above.
        # access-only / refresh-only allowed; do not require both refs.
        cur.execute(
            """UPDATE provider_account_tokens
                  SET access_ciphertext = CASE WHEN access_ciphertext IS NOT NULL THEN NULL ELSE access_ciphertext END,
                      refresh_ciphertext = CASE WHEN refresh_ciphertext IS NOT NULL THEN NULL ELSE refresh_ciphertext END,
                      updated_at=now()
                WHERE account_id=%s""",
            (account_id,),
        )
    return "migrated"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--delete-legacy", action="store_true")
    parser.add_argument("--force-verify-fail", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if not _flag_enabled("FEATURE_VAULT_V2") and not _flag_enabled("OMNIBRIDGE_VAULT_V2"):
        print("FEATURE_VAULT_V2 disabled", file=sys.stderr)
        return 2

    from grok2api.store.pg import connection, get_pool
    from grok2api.security.vault import reveal as legacy_reveal
    from grok2api.security.vault_v2 import get_vault

    get_pool()
    vault = get_vault()
    scanned = migrated = skipped = failed = 0
    limit = max(1, min(int(args.batch_size), 500))
    seen: set[str] = set()

    if not args.execute:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT account_id, access_ciphertext, refresh_ciphertext
                         FROM provider_account_tokens
                        WHERE access_ciphertext IS NOT NULL OR refresh_ciphertext IS NOT NULL
                        ORDER BY account_id
                        LIMIT %s""",
                    (limit,),
                )
                rows = list(cur.fetchall())
            conn.rollback()
        for account_id, access_ct, refresh_ct in rows:
            scanned += 1
            try:
                ok = True
                if access_ct is not None and not legacy_reveal(access_ct):
                    ok = False
                if refresh_ct is not None and not legacy_reveal(refresh_ct):
                    ok = False
                if ok:
                    migrated += 1
                else:
                    skipped += 1
            except Exception:
                failed += 1
        result = {
            "scanned": scanned,
            "migrated": migrated,
            "skipped": skipped,
            "failed": failed,
            "dry_run": 1,
            "incomplete": 1 if failed else 0,
        }
        print(result)
        return 1 if failed else 0

    # Execute: claim one row at a time under SKIP LOCKED for real processing.
    # Exclude already-seen account_ids so a permanent failure cannot monopolize the batch.
    for _ in range(limit):
        account_id = None
        try:
            with connection() as conn:
                with conn.cursor() as cur:
                    if seen:
                        cur.execute(
                            """SELECT account_id
                                 FROM provider_account_tokens
                                WHERE (access_ciphertext IS NOT NULL OR refresh_ciphertext IS NOT NULL)
                                  AND NOT (account_id = ANY(%s))
                                ORDER BY account_id
                                FOR UPDATE SKIP LOCKED
                                LIMIT 1""",
                            (list(seen),),
                        )
                    else:
                        cur.execute(
                            """SELECT account_id
                                 FROM provider_account_tokens
                                WHERE access_ciphertext IS NOT NULL OR refresh_ciphertext IS NOT NULL
                                ORDER BY account_id
                                FOR UPDATE SKIP LOCKED
                                LIMIT 1"""
                        )
                    claimed = cur.fetchone()
                    if not claimed:
                        conn.rollback()
                        break
                    account_id = str(claimed[0])
                    seen.add(account_id)
                    scanned += 1
                    try:
                        stage_refs(cur, vault, legacy_reveal, account_id)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        failed += 1
                        continue

            with connection() as conn:
                with conn.cursor() as cur:
                    try:
                        status = verify_and_maybe_delete(
                            cur,
                            vault,
                            legacy_reveal,
                            account_id,
                            delete_legacy=args.delete_legacy,
                            force_verify_fail=bool(args.force_verify_fail),
                        )
                        if status == "migrated":
                            migrated += 1
                        else:
                            skipped += 1
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        failed += 1
        except Exception:
            failed += 1
            if account_id:
                seen.add(str(account_id))

    result = {
        "scanned": scanned,
        "migrated": migrated,
        "skipped": skipped,
        "failed": failed,
        "dry_run": 0,
        "incomplete": 1 if failed else 0,
    }
    print(result)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
