"""Offline test: provisioning can reuse a saved DNSHE credential by name."""
import os
import tempfile
import unittest
from unittest.mock import patch
os.environ.setdefault('ADMIN_TOKEN', 'test-admin')
import main
import db
import dnscredentials
from fastapi.testclient import TestClient


class DnsheReferenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path, self.old_pg = db.DB_PATH, db.IS_PG
        db.DB_PATH, db.IS_PG = os.path.join(self.temp.name, 'db.sqlite'), False
        db.init_db()

    def tearDown(self):
        db.DB_PATH, db.IS_PG = self.old_path, self.old_pg
        self.temp.cleanup()

    def test_named_credential_is_used(self):
        captured = {}
        def fake_provision(cfg, on_progress=None):
            captured.update(cfg)
            return {'label':cfg['label'],'account_id':'a'*32,'access_key_id':'ak','secret_access_key':'sk',
                    'bucket':'b','endpoint':'','public_base_url':'https://img.x.example','zone_id':'z','zone_name':'x.example'}
        with patch('cfprovision.provision', fake_provision), patch('db.insert_returning_id', return_value=1):
            with patch('dnscredentials.use_credentials') as use:
                from contextlib import contextmanager
                @contextmanager
                def fake_use(_):
                    yield {'api_key':'saved-key','api_secret':'saved-secret'}
                use.side_effect = fake_use
                r = TestClient(main.app).post('/api/buckets/provision', headers={'Authorization':'Bearer test-admin'},
                    json={'label':'x','cf_email':'e','cf_global_key':'g','dnshe_credential_name':'main'})
                self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(captured['dnshe_api_key'],'saved-key')
        self.assertEqual(captured['dnshe_api_secret'],'saved-secret')

if __name__ == '__main__': unittest.main()
