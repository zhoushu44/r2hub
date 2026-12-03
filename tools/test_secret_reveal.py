"""Offline tests for administrator-only secret-reveal endpoints."""
import base64
import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('ADMIN_TOKEN', 'test-admin')
import db
import main
import cfcredentials
import dnscredentials
from fastapi.testclient import TestClient


class RevealTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path, self.old_pg = db.DB_PATH, db.IS_PG
        db.DB_PATH, db.IS_PG = os.path.join(self.temp.name, 'db.sqlite'), False
        self.env = patch.dict(os.environ, {'CF_CREDENTIALS_KEY': base64.urlsafe_b64encode(b'x' * 32).decode()})
        self.env.start(); db.init_db()
        self.client = TestClient(main.app)
        self.auth = {'Authorization': 'Bearer ' + main.ADMIN_TOKEN}
        cfcredentials.upsert('a'*32, 'user@example.test', 'global', 'token')
        dnscredentials.upsert('demo', 'dnskey', 'dnssecret')
        with db.db() as c:
            c.execute("INSERT INTO buckets(label,account_id,access_key_id,secret_access_key,bucket) VALUES(?,?,?,?,?)", ('one','a'*32,'access','secret','bucket'))

    def tearDown(self):
        self.env.stop(); db.DB_PATH, db.IS_PG = self.old_path, self.old_pg; self.temp.cleanup()

    def test_admin_and_no_store(self):
        for path, field, value in [('/api/cf-accounts/'+ 'a'*32 +'/reveal', 'global_api_key','global'),('/api/dnshe-accounts/demo/reveal','api_secret','dnssecret'),('/api/buckets/1/credentials/reveal','secret_access_key','secret')]:
            self.assertEqual(self.client.post(path).status_code, 401)
            self.assertEqual(self.client.post(path, headers={'Authorization':'Bearer upload-only'}).status_code, 401)
            r=self.client.post(path, headers=self.auth)
            self.assertEqual(r.status_code,200); self.assertEqual(r.json()[field],value)
            self.assertIn('no-store',r.headers['cache-control'])

    def test_dns_update_and_missing(self):
        r=self.client.post('/api/dnshe-accounts',headers=self.auth,json={'name':'demo','api_key':'new','api_secret':''})
        self.assertEqual(r.status_code,200)
        r=self.client.post('/api/dnshe-accounts/demo/reveal',headers=self.auth)
        self.assertEqual(r.json()['api_key'],'new'); self.assertEqual(r.json()['api_secret'],'dnssecret')
        self.assertEqual(self.client.post('/api/dnshe-accounts/missing/reveal',headers=self.auth).status_code,404)
        listing=self.client.get('/api/dnshe-accounts',headers=self.auth)
        self.assertNotIn('dnssecret',listing.text); self.assertNotIn('new',listing.text)

if __name__ == '__main__': unittest.main()
