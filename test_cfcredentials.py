import base64
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import db
import cfcredentials as cf


class CloudflareCredentialsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path, self.old_pg = db.DB_PATH, db.IS_PG
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')
        db.IS_PG = False
        self.env = patch.dict(os.environ, {'CF_CREDENTIALS_KEY': base64.urlsafe_b64encode(b'a' * 32).decode()})
        self.env.start()
        db.init_db()

    def tearDown(self):
        self.env.stop()
        db.DB_PATH, db.IS_PG = self.old_path, self.old_pg
        self.temp.cleanup()

    def test_encrypted_storage_and_metadata(self):
        meta = cf.upsert('account-unique-123', 'private@example.com', 'global-secret-123', 'token-secret-456')
        self.assertEqual(meta['account_id'], 'account-unique-123')
        self.assertTrue(meta['has_api_token'])
        self.assertNotIn('global_api_key', meta)
        self.assertEqual(cf.list_credentials(), [meta])
        with cf.use_credentials('account-unique-123') as secrets:
            self.assertEqual(secrets['api_token'], 'token-secret-456')
        self.assertEqual(secrets, {})
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            row = c.execute('SELECT * FROM cloudflare_credentials').fetchone()
        data = repr(row)
        for s in ('account-unique-123', 'private@example.com', 'global-secret-123', 'token-secret-456'):
            self.assertNotIn(s, data)

    def test_update_preserves_or_clears_secrets(self):
        cf.upsert('acc', 'old', 'global', 'token')
        cf.upsert('acc', 'new', api_token='')
        with cf.use_credentials('acc') as values:
            self.assertEqual(values['global_api_key'], 'global')
            self.assertIsNone(values['api_token'])
            self.assertEqual(values['email'], 'new')
        self.assertEqual(len(cf.list_credentials()), 1)
        self.assertIsNone(cf.get_credentials('missing'))

    def test_bad_or_missing_key_fails_closed(self):
        cf.upsert('acc', api_token='secret')
        for key in ('', 'invalid', base64.urlsafe_b64encode(b'b' * 32).decode()):
            with patch.dict(os.environ, {'CF_CREDENTIALS_KEY': key}):
                for operation in (cf.list_credentials, lambda: cf.get_credentials('acc'),
                                  lambda: cf.upsert('acc', api_token='other')):
                    with self.assertRaises(cf.CredentialError):
                        operation()

    def test_tamper_detected(self):
        cf.upsert('acc', api_token='secret')
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("UPDATE cloudflare_credentials SET api_token_cipher='v1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=='")
            c.commit()
        with self.assertRaises(cf.CredentialError):
            with cf.use_credentials('acc'):
                pass


if __name__ == '__main__':
    unittest.main()
