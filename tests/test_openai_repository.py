from __future__ import annotations

import unittest
from contextlib import contextmanager
from unittest.mock import patch

from grok2api.providers.openai import repository


class Cursor:
    def __init__(self, rows=None):
        self.calls: list[tuple[str, tuple | None]] = []
        self.rows = list(rows or [])
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return []


class Connection:
    def __init__(self, cursor: Cursor):
        self.cursor_obj = cursor
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    @contextmanager
    def cursor(self):
        yield self.cursor_obj

    def commit(self):
        self.committed = True


class RepositoryCooldownTests(unittest.TestCase):
    def test_import_upsert_advances_fencing_version(self) -> None:
        # The SQL contract is deliberately asserted without a live database;
        # integration coverage runs only against an explicitly provisioned PG.
        import inspect
        source = inspect.getsource(repository.save_account)
        self.assertIn("token_version, updated_at", source)
        self.assertIn("token_version=provider_account_tokens.token_version+1", source)

    def test_transient_failure_keeps_account_active_and_sets_cooldown(self) -> None:
        cursor = Cursor()
        conn = Connection(cursor)
        with patch.object(repository, "pg_enabled", return_value=True), patch.object(repository, "connection", return_value=conn):
            repository.mark_failure("account-1", status_code=429, message="rate limited")

        sql, params = cursor.calls[0]
        self.assertIn("status=CASE WHEN %s THEN 'login_required' ELSE 'active' END", sql)
        self.assertEqual(params[0], False)
        self.assertEqual(params[-2:], ("account-1", repository.PROVIDER))
        self.assertTrue(conn.committed)

    def test_auth_failure_marks_login_required_without_temporary_cooldown(self) -> None:
        cursor = Cursor()
        conn = Connection(cursor)
        with patch.object(repository, "pg_enabled", return_value=True), patch.object(repository, "connection", return_value=conn):
            repository.mark_failure("account-1", status_code=401, message="invalid token")

        _, params = cursor.calls[0]
        self.assertEqual(params[0], True)
        self.assertEqual(params[2], True)

    def test_selection_recovers_legacy_expired_cooldown_before_pick(self) -> None:
        cursor = Cursor(rows=[("account-1",)])
        conn = Connection(cursor)
        with patch.object(repository, "pg_enabled", return_value=True), patch.object(repository, "connection", return_value=conn), patch.object(repository, "get_account", return_value={"id": "account-1"}):
            selected = repository.select_account()

        self.assertEqual(selected, {"id": "account-1"})
        self.assertIn("status='cooldown'", cursor.calls[0][0])
        self.assertIn("FOR UPDATE SKIP LOCKED", cursor.calls[1][0])
        self.assertIn("usage_count=usage_count+1", cursor.calls[2][0])
