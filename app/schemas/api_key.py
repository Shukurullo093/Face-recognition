"""OAuth2 client + external (3rd-party) search schemas."""
from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel

# Scopes a 3rd-party client may hold.
VALID_SCOPES = {"identify", "enroll"}


class ClientCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(default_factory=lambda: ["identify"])
    expires_at: datetime | None = None
    ip_allowlist: list[str] = Field(default_factory=list)
    rate_limit: str | None = Field(default=None, max_length=32)
    daily_quota: int | None = Field(default=None, ge=1)


class ClientUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    scopes: list[str] | None = None
    is_active: bool | None = None
    expires_at: datetime | None = None
    ip_allowlist: list[str] | None = None
    rate_limit: str | None = Field(default=None, max_length=32)
    daily_quota: int | None = Field(default=None, ge=1)


class ClientRead(ORMModel):
    id: uuid.UUID
    name: str
    client_id: str
    prefix: str
    scopes: list[str]
    is_active: bool
    expires_at: datetime | None
    revoked_at: datetime | None
    ip_allowlist: list[str]
    rate_limit: str | None
    daily_quota: int | None
    created_by: str | None
    last_used_at: datetime | None
    created_at: datetime


class ClientCreated(ClientRead):
    """Returned only at creation / rotation — includes the raw secret (shown once)."""

    client_secret: str = Field(description="Raw client secret — store it now, not retrievable later")


class TokenResponse(BaseModel):
    """OAuth2 client-credentials token response (RFC 6749 §5.1)."""

    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    scope: str


class ExternalSearchResponse(BaseModel):
    """Top-1 identification result for 3rd-party callers (may be no match)."""

    matched: bool
    person_id: uuid.UUID | None = None
    full_name: str | None = None
    similarity: float | None = None
    threshold: float
