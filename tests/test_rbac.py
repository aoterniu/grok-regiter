import unittest
from unittest.mock import patch
from grok2api.domain.rbac import Principal, allows
class RBAC(unittest.TestCase):
 def test_default_deny_and_forced_change(self):
  self.assertFalse(allows(None,'accounts.read'))
  self.assertTrue(allows(Principal('u','super_admin'),'accounts.write'))
  self.assertFalse(allows(Principal('u','super_admin',True),'accounts.write'))
  self.assertTrue(allows(Principal('u','super_admin',True),'auth.change_password'))
  self.assertFalse(allows(Principal('u','admin',permissions=frozenset()),'accounts.read'))
  self.assertTrue(allows(Principal('u','admin',permissions=frozenset({'accounts.read'})),'accounts.read'))
 def test_multi_tenant_requires_database_permissions(self):
  with patch('grok2api.domain.rbac.multi_tenant_enabled',return_value=True):
   self.assertFalse(allows(Principal('u','admin'),'accounts.read'))
   self.assertFalse(allows(Principal('u','admin',permissions=frozenset()),'accounts.read'))
   self.assertTrue(allows(Principal('u','admin',permissions=frozenset({'accounts.read'})),'accounts.read'))
