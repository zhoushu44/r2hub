import base64
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import db
import cfcredentials as cf
import dnscredentials as dns


class DNSCredentialsTests(unittest.TestCase):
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

    def test_lifecycle_and_encryption(self):
        metadata = dns.upsert('sample-name', 'fake-api-key', 'fake-api-secret')
        self.assertEqual(metadata['name'], 'sample-name')
        self.assertEqual(dns.get_credentials('sample-name'), metadata)
        self.assertEqual(dns.list_credentials(), [metadata])
        self.assertNotIn('api_key', metadata)
        self.assertNotIn('api_secret', metadata)
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            row = repr(c.execute('SELECT * FROM dns_credentials').fetchone())
        for value in ('sample-name', 'fake-api-key', 'fake-api-secret'):
            self.assertNotIn(value, row)
        with dns.use_credentials('sample-name') as values:
            self.assertEqual(values, {'name': 'sample-name', 'api_key': 'fake-api-key', 'api_secret': 'fake-api-secret'})
        self.assertEqual(values, {})
        dns.upsert('sample-name', 'other-fake-key', 'other-fake-secret')
        self.assertEqual(len(dns.list_credentials()), 1)
        with dns.use_credentials('sample-name') as values:
            self.assertEqual(values['api_key'], 'other-fake-key')
        dns.delete_credentials('sample-name')
        self.assertIsNone(dns.get_credentials('sample-name'))
        self.assertEqual(dns.list_credentials(), [])
        with self.assertRaises(KeyError):
            with dns.use_credentials('sample-name'):
                pass

    def test_bad_key_and_tamper(self):
        dns.upsert('name', 'fake-key', 'fake-secret')
        for value in ('', 'invalid', base64.urlsafe_b64encode(b'b' * 32).decode()):
            with patch.dict(os.environ, {'CF_CREDENTIALS_KEY': value}):
                with self.assertRaises(cf.CredentialError):
                    dns.list_credentials()
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("UPDATE dns_credentials SET api_secret_cipher='v1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=='")
            c.commit()
        with self.assertRaises(cf.CredentialError):
            with dns.use_credentials('name'):
                pass

    def test_validation_and_exception_cleanup(self):
        for args in (('', 'a', 'b'), ('x', '', 'b'), ('x', 'a', None)):
            with self.assertRaises(ValueError):
                dns.upsert(*args)
        dns.upsert('name', 'fake-key', 'fake-secret')
        with self.assertRaisesRegex(RuntimeError, 'test'):
            with dns.use_credentials('name') as values:
                raise RuntimeError('test')
        self.assertEqual(values, {})

    def test_existing_cf_key_is_shared(self):
        cf.upsert('fake-account', api_token='fake-token')
        dns.upsert('name', 'fake-key', 'fake-secret')
        self.assertEqual(len(cf.list_credentials()), 1)
        self.assertEqual(len(dns.list_credentials()), 1)


if __name__ == '__main__':
    unittest.main()
