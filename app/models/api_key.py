"""OAuth2 client-credentials registry for 3rd-party (machine-to-machine) access.

Historically this table held opaque API keys; it is now a proper OAuth2 client
registry. A client has a public ``client_id`` and a secret (only its SHA-256
hash is stored; the raw secret is shown once). Clients exchange their credentials
at ``/oauth/token`` for a short-lived, *scoped* bearer JWT.

Capabilities are gated by ``scopes`` (e.g. ``identify``, ``enroll``): enrollment
is only possible for a client explicitly granted the ``enroll`` scope. Access
can be time-boxed (``expires_at``), revoked (``revoked_at``), restricted to
source networks (``ip_allowlist``), rate-limited per client (``rate_limit``) and
capped per day (``daily_quota``).

The table name stays ``api_keys`` for migration continuity.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ApiKey(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "api_keys"

    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Public, non-secret client identifier (safe to log / display).
    client_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    # SHA-256 of the client secret (a.k.a. the legacy raw API key). Shown once.
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)  # display hint

    # Granted scopes, e.g. {"identify", "enroll"}.
    scopes: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default="{}"
    )
    # Optional CIDR / IP allowlist; empty = allow any source.
    ip_allowlist: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default="{}"
    )
    # Per-client overrides; NULL falls back to the global EXTERNAL_RATE_LIMIT / none.
    rate_limit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    daily_quota: Mapped[int | None] = mapped_column(Integer, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # ---- derived helpers (not persisted) ----
    def is_usable(self, now: datetime) -> bool:
        if not self.is_active or self.revoked_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= now:
            return False
        return True

    def has_scope(self, scope: str) -> bool:
        return scope in (self.scopes or [])
