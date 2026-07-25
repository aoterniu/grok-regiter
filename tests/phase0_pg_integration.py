"""Destructive Phase 0 checks for an explicitly isolated PostgreSQL database.

This file is intentionally not named ``test_*.py``: the shell integration gate
provisions the database and opts in explicitly before executing it.
"""
from __future__ import annotations

import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

if os.getenv("OMNIBRIDGE_PHASE0_INTEGRATION") != "1":
    raise SystemExit("refusing to run without OMNIBRIDGE_PHASE0_INTEGRATION=1")

from grok2api.providers.openai import repository
from grok2api.store.pg import connection, get_pool

PREFIX = "phase0-"


def _save(index: int) -> dict:
    return repository.save_account(
        {
            "id": f"{PREFIX}{index}",
            "email": f"{PREFIX}{index}@example.invalid",
            "access_token": f"test-access-{index}",
            "refresh_token": f"test-refresh-{index}",
            "expires_at": time.time() + 3600,
        }
    )


def _row(sql: str, params: tuple = ()):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            value = cur.fetchone()
        conn.commit()
    return value


def _execute(sql: str, params: tuple = ()) -> None:
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()


class Phase0PostgresIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        get_pool()

    def setUp(self) -> None:
        _execute("DELETE FROM provider_accounts WHERE id LIKE %s", (PREFIX + "%",))
        # The migration fixture retains one deliberately opaque legacy token to
        # prove data preservation. Keep it outside runtime account selection.
        _execute("UPDATE provider_accounts SET enabled=false WHERE id NOT LIKE %s", (PREFIX + "%",))

    def tearDown(self) -> None:
        _execute("DELETE FROM provider_accounts WHERE id LIKE %s", (PREFIX + "%",))

    def test_cooldown_and_failure_state_transitions(self) -> None:
        for index in range(3):
            _save(index)
        _execute(
            """UPDATE provider_accounts
                  SET usage_count=CASE id WHEN %s THEN 5 ELSE 0 END,
                      status=CASE id WHEN %s THEN 'cooldown' ELSE 'active' END,
                      cooldown_until=CASE
                        WHEN id=%s THEN now()-interval '1 second'
                        WHEN id=%s THEN now()+interval '1 hour'
                        ELSE NULL END
                WHERE id LIKE %s""",
            (f"{PREFIX}0", f"{PREFIX}1", f"{PREFIX}1", f"{PREFIX}2", PREFIX + "%"),
        )

        selected = repository.select_account()
        self.assertIsNotNone(selected)
        self.assertEqual(selected["id"], f"{PREFIX}1")
        recovered = _row(
            "SELECT status,usage_count FROM provider_accounts WHERE id=%s",
            (f"{PREFIX}1",),
        )
        self.assertEqual(recovered, ("active", 1))

        _execute(
            "UPDATE provider_accounts SET enabled=false WHERE id IN (%s,%s)",
            (f"{PREFIX}0", f"{PREFIX}1"),
        )
        self.assertIsNone(repository.select_account())

        repository.mark_failure(f"{PREFIX}0", status_code=429, message="rate limited")
        transient = _row(
            "SELECT status,cooldown_until>now() FROM provider_accounts WHERE id=%s",
            (f"{PREFIX}0",),
        )
        self.assertEqual(transient, ("active", True))

        repository.mark_failure(f"{PREFIX}1", status_code=None, message="network")
        network = _row(
            "SELECT status,cooldown_until>now() FROM provider_accounts WHERE id=%s",
            (f"{PREFIX}1",),
        )
        self.assertEqual(network, ("active", True))

        repository.mark_failure(f"{PREFIX}2", status_code=401, message="unauthorized")
        permanent = _row(
            "SELECT status FROM provider_accounts WHERE id=%s",
            (f"{PREFIX}2",),
        )
        self.assertEqual(permanent, ("login_required",))

    def test_concurrent_selection_does_not_lose_usage_updates(self) -> None:
        count = 4
        for index in range(count):
            _save(index)
        barrier = Barrier(count)

        def select_once(_: int) -> str:
            barrier.wait(timeout=10)
            selected = repository.select_account()
            self.assertIsNotNone(selected)
            return str(selected["id"])

        with ThreadPoolExecutor(max_workers=count) as executor:
            selected_ids = list(executor.map(select_once, range(count)))

        # SKIP LOCKED prevents waiting on a row that is currently claimed, but
        # it is not a request-duration lease: a very fast transaction may be
        # selected again after commit. The correctness invariant here is that
        # every result is eligible and every atomic increment is preserved.
        self.assertEqual(len(selected_ids), count)
        self.assertTrue(all(value.startswith(PREFIX) for value in selected_ids))
        rows = _row(
            "SELECT count(*),sum(usage_count) FROM provider_accounts WHERE id LIKE %s",
            (PREFIX + "%",),
        )
        self.assertEqual(rows, (count, count))

    def test_token_fencing_blocks_refresh_and_import_lost_updates(self) -> None:
        _save(0)
        first = repository.get_account(f"{PREFIX}0", include_tokens=True)
        self.assertIsNotNone(first)
        self.assertEqual(first["token_version"], 1)

        # An administrator import wins and advances the same fencing counter.
        repository.save_account(
            {
                "id": f"{PREFIX}0",
                "email": f"{PREFIX}0@example.invalid",
                "access_token": "test-import-winner",
                "refresh_token": "test-import-refresh",
                "expires_at": time.time() + 3600,
            }
        )
        imported = repository.get_account(f"{PREFIX}0", include_tokens=True)
        self.assertEqual(imported["token_version"], 2)

        stale_write = repository.update_tokens(
            f"{PREFIX}0",
            access_token="test-stale-refresh",
            refresh_token="test-stale-rotation",
            expires_at=time.time() + 3600,
            expected_version=first["token_version"],
        )
        self.assertFalse(stale_write)
        after_stale = repository.get_account(f"{PREFIX}0", include_tokens=True)
        self.assertEqual(after_stale["token_version"], 2)
        self.assertEqual(after_stale["access_token"], "test-import-winner")

        version = imported["token_version"]
        winner = repository.update_tokens(
            f"{PREFIX}0",
            access_token="test-refresh-winner",
            refresh_token="test-rotated-winner",
            expires_at=time.time() + 3600,
            expected_version=version,
        )
        loser = repository.update_tokens(
            f"{PREFIX}0",
            access_token="test-refresh-loser",
            refresh_token="test-rotated-loser",
            expires_at=time.time() + 3600,
            expected_version=version,
        )
        self.assertTrue(winner)
        self.assertFalse(loser)
        final = repository.get_account(f"{PREFIX}0", include_tokens=True)
        self.assertEqual(final["token_version"], 3)
        self.assertEqual(final["access_token"], "test-refresh-winner")
        self.assertEqual(final["refresh_token"], "test-rotated-winner")


if __name__ == "__main__":
    unittest.main(verbosity=2)
