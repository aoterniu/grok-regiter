import unittest
from unittest.mock import patch
from grok2api.domain.rbac_repository import audit
class AuditBoundary(unittest.TestCase):
 def test_failure_is_stable_and_unchained(self):
  secret='not-a-real-secret-value'
  with patch('grok2api.domain.rbac_repository.pg_enabled',side_effect=RuntimeError(secret)):
   with self.assertRaises(RuntimeError) as caught: audit(None,'x',detail={'token':secret})
  self.assertEqual(str(caught.exception),'audit write failed')
  self.assertIsNone(caught.exception.__cause__)
  self.assertNotIn(secret,repr(caught.exception))
 def test_invalid_action_is_stable(self):
  with self.assertRaisesRegex(RuntimeError,'audit write failed'): audit(None,'')
 def test_connection_execute_and_commit_failures_are_suppressed(self):
  secret='test-secret-db-boundary'
  class Cursor:
   def __enter__(self): return self
   def __exit__(self,*_): return False
   def execute(self,*_): raise RuntimeError(secret)
  class Conn:
   def __init__(self, execute=False): self.execute_fail=execute
   def __enter__(self): return self
   def __exit__(self,*_): return False
   def cursor(self): return Cursor()
   def commit(self): raise RuntimeError(secret)
  for mode in ('connection','execute','commit'):
   with self.subTest(mode=mode), patch('grok2api.domain.rbac_repository.pg_enabled',return_value=True):
    if mode=='connection': ctx=patch('grok2api.domain.rbac_repository.connection',side_effect=RuntimeError(secret))
    elif mode=='execute': ctx=patch('grok2api.domain.rbac_repository.connection',return_value=Conn(True))
    else:
     class GoodCursor:
      def __enter__(self): return self
      def __exit__(self,*_): return False
      def execute(self,*_): pass
     class CommitConn(Conn):
      def cursor(self): return GoodCursor()
     ctx=patch('grok2api.domain.rbac_repository.connection',return_value=CommitConn())
    with ctx, self.assertRaises(RuntimeError) as caught: audit(None,'x',detail={'token':secret})
    self.assertEqual(str(caught.exception),'audit write failed'); self.assertIsNone(caught.exception.__cause__); self.assertTrue(caught.exception.__suppress_context__); self.assertNotIn(secret,repr(caught.exception))
 def test_redaction_and_serialization_failures_are_suppressed(self):
  secret='test-secret-boundary'
  for target in ('redact','json_dump'):
   with self.subTest(target=target), patch('grok2api.domain.rbac_repository.pg_enabled',return_value=True), patch('grok2api.domain.rbac_repository.'+target,side_effect=RuntimeError(secret)):
    with self.assertRaises(RuntimeError) as caught: audit(None,'x',detail={'password':secret})
    self.assertEqual(str(caught.exception),'audit write failed')
    self.assertIsNone(caught.exception.__cause__)
    self.assertTrue(caught.exception.__suppress_context__)
    self.assertNotIn(secret,repr(caught.exception))
