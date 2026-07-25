import unittest
from grok2api.mail.outlook_provisioning import preview

class OutlookProvisioningTests(unittest.TestCase):
    def test_preview_is_deterministic_and_does_not_create_accounts(self):
        self.assertEqual(preview(domain="contoso.com", prefix="agent", start_index=2, count=2), [{"upn":"agent2@contoso.com","display_name":"agent2"},{"upn":"agent3@contoso.com","display_name":"agent3"}])
    def test_preview_rejects_invalid_identity(self):
        with self.assertRaises(ValueError): preview(domain="bad", prefix="a!", start_index=0, count=1)
