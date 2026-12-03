"""Encrypted DNSHE credentials for trusted server-side use.

Uses the same CF_CREDENTIALS_KEY configuration and key check as cfcredentials.
Keep that key backed up: changing or losing it makes stored credentials unusable.
"""
import hashlib
import hmac
from contextlib import contextmanager

from cfcredentials import CredentialError, _keys, _verify_key, _encrypt, _decrypt
from db import db


def _dns_keys():
    encryption, lookup = _keys()
    # Domain separation prevents DNS names/ciphertexts being exchanged with CF records.
    return (hmac.new(encryption, b'dnshe-credentials/encryption/v1', hashlib.sha256).digest(),
            hmac.new(lookup, b'dnshe-credentials/lookup/v1', hashlib.sha256).digest(), lookup)


def _reference(name, lookup):
    if not isinstance(name, str) or not name.strip():
        raise ValueError('name is required')
    return hmac.new(lookup, name.encode('utf-8'), hashlib.sha256).hexdigest()


def _metadata(row, key):
    return {'name': _decrypt(row['name_cipher'], key, row['name_ref'], 'dnshe:name'),
            'created_at': row['created_at'], 'updated_at': row['updated_at']}


def upsert(name, api_key, api_secret):
    """Insert or replace a named credential pair atomically; return metadata only."""
    key, lookup, verifier_key = _dns_keys()
    ref = _reference(name, lookup)
    if any(not isinstance(value, str) or not value for value in (api_key, api_secret)):
        raise ValueError('api_key and api_secret must be nonempty strings')
    values = (ref, _encrypt(name, key, ref, 'dnshe:name'),
              _encrypt(api_key, key, ref, 'dnshe:api_key'),
              _encrypt(api_secret, key, ref, 'dnshe:api_secret'))
    with db() as conn:
        _verify_key(conn, verifier_key)
        conn.execute('''INSERT INTO dns_credentials
            (name_ref, name_cipher, api_key_cipher, api_secret_cipher) VALUES (?, ?, ?, ?)
            ON CONFLICT(name_ref) DO UPDATE SET
              name_cipher=excluded.name_cipher, api_key_cipher=excluded.api_key_cipher,
              api_secret_cipher=excluded.api_secret_cipher, updated_at=CURRENT_TIMESTAMP''', values)
        row = conn.execute('SELECT * FROM dns_credentials WHERE name_ref=?', (ref,)).fetchone()
        return _metadata(row, key)


def get_credentials(name):
    """Return metadata by name, or None; secrets are never returned."""
    key, lookup, verifier_key = _dns_keys()
    ref = _reference(name, lookup)
    with db() as conn:
        _verify_key(conn, verifier_key)
        row = conn.execute('SELECT * FROM dns_credentials WHERE name_ref=?', (ref,)).fetchone()
    return _metadata(row, key) if row else None


def list_credentials():
    """Return metadata only, without either credential secret."""
    key, _, verifier_key = _dns_keys()
    with db() as conn:
        _verify_key(conn, verifier_key)
        rows = conn.execute('SELECT * FROM dns_credentials ORDER BY created_at, name_ref').fetchall()
    return [_metadata(row, key) for row in rows]


def delete_credentials(name):
    """Delete the local record; does not revoke provider credentials."""
    _, lookup, verifier_key = _dns_keys()
    ref = _reference(name, lookup)
    with db() as conn:
        _verify_key(conn, verifier_key)
        conn.execute('DELETE FROM dns_credentials WHERE name_ref=?', (ref,))


@contextmanager
def use_credentials(name):
    """Yield plaintext to trusted backend code only; clear the dict on exit."""
    key, lookup, verifier_key = _dns_keys()
    ref = _reference(name, lookup)
    with db() as conn:
        _verify_key(conn, verifier_key)
        row = conn.execute('SELECT * FROM dns_credentials WHERE name_ref=?', (ref,)).fetchone()
    if row is None:
        raise KeyError('DNSHE credential not found')
    values = {'name': _decrypt(row['name_cipher'], key, ref, 'dnshe:name'),
              'api_key': _decrypt(row['api_key_cipher'], key, ref, 'dnshe:api_key'),
              'api_secret': _decrypt(row['api_secret_cipher'], key, ref, 'dnshe:api_secret')}
    try:
        yield values
    finally:
        values.clear()
