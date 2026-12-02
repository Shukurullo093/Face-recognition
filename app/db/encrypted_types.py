"""SQLAlchemy ``TypeDecorator``s that transparently encrypt column values.

A column declared ``EncryptedString`` looks like ``str`` to the ORM and the rest
of the app, but is stored as a ``BYTEA`` ciphertext token (see ``app.core.crypto``).
Encryption happens on bind (write), decryption on result (read) — services and
repositories stay oblivious to it.

Decryption failures are surfaced loudly rather than silently returning ``None``:
a decrypt error means key loss or tampering, which must not masquerade as empty
data.
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import LargeBinary
from sqlalchemy.types import TypeDecorator

from app.core.crypto import decrypt, encrypt


class EncryptedString(TypeDecorator):
    """UTF-8 text encrypted at rest. Python type: ``str | None``."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Any) -> bytes | None:
        if value is None:
            return None
        return encrypt(value.encode("utf-8"))

    def process_result_value(self, value: bytes | None, dialect: Any) -> str | None:
        if value is None:
            return None
        return decrypt(bytes(value)).decode("utf-8")


class EncryptedJSON(TypeDecorator):
    """Arbitrary JSON-serialisable value encrypted at rest. Python type: ``Any``."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> bytes | None:
        if value is None:
            return None
        return encrypt(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    def process_result_value(self, value: bytes | None, dialect: Any) -> Any:
        if value is None:
            return None
        return json.loads(decrypt(bytes(value)).decode("utf-8"))


class EncryptedBytes(TypeDecorator):
    """Raw binary blob encrypted at rest (e.g. a JPEG thumbnail). Python type: ``bytes``."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: bytes | None, dialect: Any) -> bytes | None:
        if value is None:
            return None
        return encrypt(bytes(value))

    def process_result_value(self, value: bytes | None, dialect: Any) -> bytes | None:
        if value is None:
            return None
        return decrypt(bytes(value))
