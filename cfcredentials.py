"""Encrypted Cloudflare credentials. Never return secrets from list/get APIs.

Set CF_CREDENTIALS_KEY to a URL-safe base64 encoding of 32 random bytes.
Changing or losing it makes existing records inaccessible; back it up securely.
"""
import base64
import binascii
import hashlib
import hmac
import os
from contextlib import contextmanager

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from db import db


class CredentialError(RuntimeError):
    """Configuration or integrity failure; contains no credential values."""


def _keys():
    raw = os.environ.get("CF_CREDENTIALS_KEY", "")
    try:
        key = base64.b64decode(raw.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeError, binascii.Error):
        raise CredentialError("Invalid CF_CREDENTIALS_KEY") from None
    if len(key) != 32:
        raise CredentialError("CF_CREDENTIALS_KEY must encode exactly 32 bytes")
    return (hmac.new(key, b"cloudflare-credentials/encryption/v1", hashlib.sha256).digest(),
            hmac.new(key, b"cloudflare-credentials/lookup/v1", hashlib.sha256).digest())


def _verify_key(conn, lookup_key):
    verifier = hmac.new(lookup_key, b"cloudflare-credentials/key-check/v1", hashlib.sha256).hexdigest()
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO NOTHING",
                 ("cfcredentials_key_check_v1", verifier))
    row = conn.execute("SELECT v FROM meta WHERE k=?", ("cfcredentials_key_check_v1",)).fetchone()
    if not hmac.compare_digest(row["v"], verifier):
        raise CredentialError("CF_CREDENTIALS_KEY does not match the configured key")


def _reference(account_id, lookup_key):
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("account_id is required")
    return hmac.new(lookup_key, account_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _encrypt(value, key, ref, field):
    nonce = os.urandom(12)
    aad = ("cfcredentials:v1:" + ref + ":" + field).encode()
    payload = nonce + AESGCM(key).encrypt(nonce, value.encode("utf-8"), aad)
    return "v1:" + base64.urlsafe_b64encode(payload).decode("ascii")


def _decrypt(value, key, ref, field):
    try:
        if not value.startswith("v1:"):
            raise ValueError()
        payload = base64.b64decode(value[3:].encode("ascii"), altchars=b"-_", validate=True)
        aad = ("cfcredentials:v1:" + ref + ":" + field).encode()
        return AESGCM(key).decrypt(payload[:12], payload[12:], aad).decode("utf-8")
    except (ValueError, UnicodeError, binascii.Error, InvalidTag, TypeError):
        raise CredentialError("Credential decryption failed") from None


def _metadata(row, key):
    ref = row["account_ref"]
    return {"account_id": _decrypt(row["account_id_cipher"], key, ref, "account_id"),
            "email": _decrypt(row["email_cipher"], key, ref, "email"),
            "has_global_api_key": row["global_api_key_cipher"] is not None,
            "has_api_token": row["api_token_cipher"] is not None,
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


def upsert(account_id, email='', global_api_key=None, api_token=None):
    """Insert/update atomically. None preserves each existing secret; '' clears it."""
    key, lookup = _keys()
    ref = _reference(account_id, lookup)
    if not isinstance(email, str) or any(v is not None and not isinstance(v, str)
                                          for v in (global_api_key, api_token)):
        raise ValueError("credential values must be strings")
    def secret(value, field):
        return None if value is None else (_encrypt(value, key, ref, field) if value else '')
    account_cipher = _encrypt(account_id, key, ref, "account_id")
    email_cipher = _encrypt(email, key, ref, "email")
    with db() as conn:
        _verify_key(conn, lookup)
        conn.execute("""INSERT INTO cloudflare_credentials
            (account_ref, account_id_cipher, email_cipher, global_api_key_cipher, api_token_cipher)
            VALUES (?, ?, ?, NULLIF(?, ''), NULLIF(?, ''))
            ON CONFLICT(account_ref) DO UPDATE SET
              account_id_cipher=excluded.account_id_cipher, email_cipher=excluded.email_cipher,
              global_api_key_cipher=CASE WHEN CAST(? AS INTEGER) IS NULL THEN cloudflare_credentials.global_api_key_cipher ELSE NULLIF(?, '') END,
              api_token_cipher=CASE WHEN CAST(? AS INTEGER) IS NULL THEN cloudflare_credentials.api_token_cipher ELSE NULLIF(?, '') END,
              updated_at=CURRENT_TIMESTAMP""",
            (ref, account_cipher, email_cipher, secret(global_api_key, 'global_api_key'),
             secret(api_token, 'api_token'), global_api_key is not None and 1 or None,
             secret(global_api_key, 'global_api_key'), api_token is not None and 1 or None,
             secret(api_token, 'api_token')))
    return get_credentials(account_id)


def get_credentials(account_id):
    key, lookup = _keys()
    ref = _reference(account_id, lookup)
    with db() as conn:
        _verify_key(conn, lookup)
        row = conn.execute("SELECT * FROM cloudflare_credentials WHERE account_ref=?", (ref,)).fetchone()
    return _metadata(row, key) if row else None


def list_credentials():
    key, lookup = _keys()
    with db() as conn:
        _verify_key(conn, lookup)
        rows = conn.execute("SELECT * FROM cloudflare_credentials ORDER BY created_at, account_ref").fetchall()
    return [_metadata(row, key) for row in rows]


def delete_credentials(account_id):
    """Remove stored credentials without revoking them at Cloudflare."""
    _, lookup = _keys()
    ref = _reference(account_id, lookup)
    with db() as conn:
        _verify_key(conn, lookup)
        conn.execute("DELETE FROM cloudflare_credentials WHERE account_ref=?", (ref,))


@contextmanager
def use_credentials(account_id):
    """Yield secrets for trusted server-side use only. Never serialize or log them."""
    key, lookup = _keys()
    ref = _reference(account_id, lookup)
    with db() as conn:
        _verify_key(conn, lookup)
        row = conn.execute("SELECT * FROM cloudflare_credentials WHERE account_ref=?", (ref,)).fetchone()
    if row is None:
        raise KeyError("Cloudflare account not found")
    values = {"account_id": _decrypt(row["account_id_cipher"], key, ref, "account_id"),
              "email": _decrypt(row["email_cipher"], key, ref, "email"),
              "global_api_key": _decrypt(row["global_api_key_cipher"], key, ref, "global_api_key") if row["global_api_key_cipher"] else None,
              "api_token": _decrypt(row["api_token_cipher"], key, ref, "api_token") if row["api_token_cipher"] else None}
    try:
        yield values
    finally:
        values.clear()
