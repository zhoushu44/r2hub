"""Offline tests for admin-only Cloudflare account and zone controls."""
import os
import unittest
from unittest.mock import patch
from contextlib import contextmanager
os.environ.setdefault('ADMIN_TOKEN', 'test-admin')
os.environ.setdefault('DB_PATH', ':memory:')
import main
from fastapi import HTTPException


@contextmanager
def credentials(account_id):
    yield {'email': 'user@example.com', 'global_api_key': 'key', 'api_token': None}


class FakeDb:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, *args): return self
    def fetchone(self):
        return {'account_id': 'a' * 32, 'bucket': 'example', 'public_base_url': 'https://img.example.com'}


class FakeCF:
    wrong_account = False
    calls = []
    def __init__(self, *args): pass
    def _req(self, method, path, *args):
        if '/domains/custom' in path: return {'domains': [{'domain': 'img.example.com', 'enabled': True}]}
        if 'name=example.com' in path: return [{'name': 'example.com', 'id': 'zone', 'account': {'id': 'a' * 32}}]
        return []
    def zone_get(self, zone_id):
        return {'id': 'zone', 'name': 'example.com', 'status': 'active', 'account': {'id': ('b' if self.wrong_account else 'a') * 32}}
    def enable_image_transformations(self, zone_id):
        self.calls.append(zone_id)
        return {'value': 'on'}


class EndpointTests(unittest.TestCase):
    def setUp(self): FakeCF.calls = []; FakeCF.wrong_account = False
    def test_valid_and_wrong_account(self):
        with patch('main.db', FakeDb), patch('cfcredentials.use_credentials', credentials), patch('cfprovision.CF', FakeCF):
            self.assertEqual(main.enable_bucket_transformations(1)['status'], 'enabled')
            FakeCF.wrong_account = True
            with self.assertRaises(HTTPException): main.enable_bucket_transformations(1)
            self.assertEqual(FakeCF.calls, ['zone'])

    def test_no_credentials_no_secret_in_error(self):
        @contextmanager
        def broken(_): raise RuntimeError('secret should not leak'); yield
        with patch('main.db', FakeDb), patch('cfcredentials.use_credentials', broken), patch('cfprovision.CF', FakeCF):
            with self.assertRaises(HTTPException) as ctx: main.enable_bucket_transformations(1)
            self.assertNotIn('secret', ctx.exception.detail)


if __name__ == '__main__': unittest.main()
