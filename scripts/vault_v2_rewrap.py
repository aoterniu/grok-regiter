#!/usr/bin/env python3
"""Batch rewrap Vault V2 secrets onto the active KEK. Does not connect to production by default."""
from __future__ import annotations

import argparse
import os
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Vault V2 rewrap worker")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--kek-id", default=None)
    parser.add_argument("--kek-version", type=int, default=None)
    args = parser.parse_args(argv)

    # Fail closed unless FEATURE_VAULT_V2 is explicitly enabled in env
    if (os.getenv("FEATURE_VAULT_V2") or "0").strip() not in {"1", "true", "yes", "on"}:
        print("FEATURE_VAULT_V2 is disabled", file=sys.stderr)
        return 2
    try:
        from grok2api.security.vault_v2 import get_vault
        result = get_vault().rewrap_batch(
            target_kek_id=args.kek_id,
            target_kek_version=args.kek_version,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            actor="vault_v2_rewrap",
        )
    except Exception as exc:
        print(f"rewrap failed: {exc.__class__.__name__}", file=sys.stderr)
        return 1
    print(result)
    if result.get("incomplete") or result.get("failed"):
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
