"""Application-level cryptography: envelope encryption for PII / biometric data
and HMAC *blind indexes* for equality lookups over encrypted columns.

Design
------
- Sensitive PII (person ``full_name``, ``external_id``, ``metadata``) and the
  face ``thumbnail`` (a near-reconstructable biometric image) are encrypted at
  the *application* layer with AES-256-GCM before they ever reach PostgreSQL, so
  a database dump, read replica or backup leak never exposes them in the clear.
- The 512-D ArcFace ``embedding`` is intentionally **not** app-encrypted: it is
  the key of the pgvector HNSW ANN index and must stay queryable for 1:N search.
  It is a non-invertible mathematical template, protected instead by
  DB/disk-level encryption + strict access control (see ``docs/SECURITY_AUDIT.md``).
- **Key rotation**: ciphertext tokens are self-describing (they embed the key
  id), so data written under an old key stays readable after the active key
  changes. Re-encryption to the new key is a background concern, not required
  for correctness.
- **Blind indexes**: equality lookups (find a person by ``external_id`` or by
  ``full_name``) cannot scan ciphertext, so each searchable field also stores a
  deterministic ``HMAC-SHA256`` value under a *separate* key. Blind indexes leak
  only equality (two equal plaintexts share an index), never the plaintext.

Token layout (bytes)::

    MAGIC(4) | kid_len(1) | kid | nonce(12) | ciphertext+tag

AAD binds the key id so a token cannot be replayed under a different key entry.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import threading
from functools import lru_cache

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings

_MAGIC = b"FRC1"
_NONCE_LEN = 12
_KEY_LEN = 32  # AES-256


class CryptoConfigError(RuntimeError):
    """Raised when encryption keys are missing or malformed at startup."""


def _decode_key(raw: str) -> bytes:
    """Decode a base64 (standard or url-safe) 32-byte key."""
    pad = "=" * (-len(raw) % 4)
    try:
        key = base64.urlsafe_b64decode(raw + pad)
    except Exception as exc:  # noqa: BLE001
        raise CryptoConfigError(f"encryption key is not valid base64: {exc}") from exc
    if len(key) != _KEY_LEN:
        raise CryptoConfigError(
            f"encryption key must decode to {_KEY_LEN} bytes, got {len(key)}"
        )
    return key


class Keyring:
    """Holds the AES-GCM data keys (by id) and the blind-index HMAC key."""

    def __init__(self, keys: dict[str, bytes], active_kid: str, index_key: bytes) -> None:
        if not keys:
            raise CryptoConfigError("no encryption keys configured (ENCRYPTION_KEYS)")
        if active_kid not in keys:
            raise CryptoConfigError(
                f"ENCRYPTION_ACTIVE_KID '{active_kid}' not present in ENCRYPTION_KEYS"
            )
        self._keys = keys
        self._active_kid = active_kid
        self._ciphers = {kid: AESGCM(k) for kid, k in keys.items()}
        self._index_key = index_key

    @classmethod
    def from_settings(cls) -> "Keyring":
        raw_keys = (settings.ENCRYPTION_KEYS or "").strip()
        if not raw_keys:
            raise CryptoConfigError(
                "ENCRYPTION_KEYS is empty. Generate one with:\n"
                "  python -c \"import secrets,base64;"
                "print('k1:'+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())\""
            )
        keys: dict[str, bytes] = {}
        for entry in raw_keys.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" not in entry:
                raise CryptoConfigError(
                    "ENCRYPTION_KEYS entries must be 'kid:base64key' (got no ':')"
                )
            kid, b64 = entry.split(":", 1)
            kid = kid.strip()
            if not kid or len(kid) > 32:
                raise CryptoConfigError(f"invalid key id: '{kid}'")
            keys[kid] = _decode_key(b64.strip())
        active = (settings.ENCRYPTION_ACTIVE_KID or next(iter(keys))).strip()
        index_key = _decode_key((settings.BLIND_INDEX_KEY or "").strip()) if settings.BLIND_INDEX_KEY else b""
        if not index_key:
            raise CryptoConfigError("BLIND_INDEX_KEY is empty (needed for lookups on encrypted fields)")
        return cls(keys, active, index_key)

    # ---- authenticated encryption ----
    def encrypt(self, plaintext: bytes) -> bytes:
        kid = self._active_kid
        kid_b = kid.encode("utf-8")
        import os

        nonce = os.urandom(_NONCE_LEN)
        ct = self._ciphers[kid].encrypt(nonce, plaintext, kid_b)
        return _MAGIC + bytes([len(kid_b)]) + kid_b + nonce + ct

    def decrypt(self, token: bytes) -> bytes:
        if not token or token[:4] != _MAGIC:
            raise CryptoConfigError("ciphertext has no FRC1 magic header (corrupt or unencrypted)")
        kid_len = token[4]
        off = 5
        kid_b = token[off : off + kid_len]
        off += kid_len
        nonce = token[off : off + _NONCE_LEN]
        off += _NONCE_LEN
        ct = token[off:]
        kid = kid_b.decode("utf-8")
        cipher = self._ciphers.get(kid)
        if cipher is None:
            raise CryptoConfigError(f"no key for id '{kid}' — cannot decrypt (rotation gap?)")
        return cipher.decrypt(nonce, ct, kid_b)

    # ---- blind index (deterministic, for equality lookups) ----
    def blind_index(self, value: str) -> str:
        normalized = value.strip().casefold().encode("utf-8")
        return hmac.new(self._index_key, normalized, hashlib.sha256).hexdigest()


_lock = threading.Lock()
_keyring: Keyring | None = None


def get_keyring() -> Keyring:
    """Process-wide keyring singleton (lazy, thread-safe)."""
    global _keyring
    if _keyring is None:
        with _lock:
            if _keyring is None:
                _keyring = Keyring.from_settings()
    return _keyring


# Convenience module-level helpers used by the TypeDecorators.
def encrypt(plaintext: bytes) -> bytes:
    return get_keyring().encrypt(plaintext)


def decrypt(token: bytes) -> bytes:
    return get_keyring().decrypt(token)


def blind_index(value: str) -> str:
    return get_keyring().blind_index(value)


@lru_cache(maxsize=1)
def crypto_self_test() -> bool:
    """Round-trip sanity check run at startup to fail fast on misconfig."""
    kr = get_keyring()
    sample = b"face-recognition-crypto-self-test"
    assert kr.decrypt(kr.encrypt(sample)) == sample
    assert kr.blind_index("Jane Doe") == kr.blind_index("  jane doe ")
    return True
