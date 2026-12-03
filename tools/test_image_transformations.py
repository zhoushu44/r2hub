"""Offline tests for best-effort zone image transformations during provisioning."""
import unittest
from unittest.mock import patch

import cfprovision


class FakeCF:
    calls = []
    behavior = "enabled"

    def __init__(self, email, key):
        pass

    def zone_by_name(self, name):
        account = "other" if self.behavior == "wrong_account" else "acct"
        return {"id": "zone", "name": name, "account": {"id": account}}

    def bucket_exists(self, account_id, bucket):
        return True

    def bucket_domain_attach(self, *args):
        pass

    def enable_image_transformations(self, zone_id):
        self.calls.append(zone_id)
        if self.behavior == "failed":
            raise cfprovision.CFError("forbidden")
        return {"value": "on"}

    def token_create_s3(self, *args):
        return {"access_key_id": "access", "secret_access_key": "secret", "token_id": "token"}


class TransformationsTest(unittest.TestCase):
    def setUp(self):
        FakeCF.calls = []
        FakeCF.behavior = "enabled"
        self.cfg = {"label": "demo", "cf_email": "e", "cf_global_key": "k", "account_id": "acct", "zone_name": "example.com", "wait_zone": False}

    def run_provision(self):
        with patch.object(cfprovision, "CF", FakeCF):
            return cfprovision.provision(self.cfg)

    def test_enabled(self):
        result = self.run_provision()
        self.assertEqual(result["image_transformations"]["status"], "enabled")
        self.assertEqual(FakeCF.calls, ["zone"])

    def test_failure_does_not_block_onboarding(self):
        FakeCF.behavior = "failed"
        result = self.run_provision()
        self.assertEqual(result["image_transformations"]["status"], "failed")
        self.assertEqual(result["bucket"], "img-demo")
        self.assertNotIn("forbidden", str(result))

    def test_wrong_account_or_host_never_modified(self):
        FakeCF.behavior = "wrong_account"
        self.assertEqual(self.run_provision()["image_transformations"]["status"], "failed")
        self.assertEqual(FakeCF.calls, [])
        FakeCF.behavior = "enabled"
        self.cfg["public_host"] = "outside.example.net"
        self.assertEqual(self.run_provision()["image_transformations"]["status"], "failed")
        self.assertEqual(FakeCF.calls, [])

    def test_cloudflare_api_request(self):
        client = cfprovision.CF("e", "k")
        with patch.object(client, "_req", return_value={"value": "on"}) as request:
            client.enable_image_transformations("zone")
        request.assert_called_once_with("PATCH", "/zones/zone/settings/transformations", {"value": "on"})


if __name__ == "__main__":
    unittest.main()
