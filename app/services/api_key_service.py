"""OAuth2 client management + client-credentials authentication."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.core.exceptions import (
    AuthenticationError,
    EntityConflictError,
    EntityNotFoundError,
)
from app.core.security import (
    constant_time_eq,
    generate_client_credentials,
    hash_api_key,
)
from app.models.api_key import ApiKey
from app.repositories.api_key_repo import ApiKeyRepository
from app.schemas.api_key import VALID_SCOPES, ClientCreated


def _validate_scopes(scopes: list[str]) -> list[str]:
    cleaned = [s.strip() for s in scopes if s.strip()]
    bad = set(cleaned) - VALID_SCOPES
    if bad:
        raise EntityConflictError(
            f"unknown scope(s): {sorted(bad)}; valid scopes are {sorted(VALID_SCOPES)}"
        )
    return cleaned


class ApiKeyService:
    def __init__(self, repo: ApiKeyRepository) -> None:
        self.repo = repo

    def _to_created(self, entity: ApiKey, secret: str) -> ClientCreated:
        return ClientCreated(
            id=entity.id,
            name=entity.name,
            client_id=entity.client_id,
            prefix=entity.prefix,
            scopes=entity.scopes,
            is_active=entity.is_active,
            expires_at=entity.expires_at,
            revoked_at=entity.revoked_at,
            ip_allowlist=entity.ip_allowlist,
            rate_limit=entity.rate_limit,
            daily_quota=entity.daily_quota,
            created_by=entity.created_by,
            last_used_at=entity.last_used_at,
            created_at=entity.created_at,
            client_secret=secret,
        )

    async def create(
        self,
        name: str,
        *,
        scopes: list[str],
        created_by: str | None,
        expires_at: datetime | None = None,
        ip_allowlist: list[str] | None = None,
        rate_limit: str | None = None,
        daily_quota: int | None = None,
    ) -> ClientCreated:
        scopes = _validate_scopes(scopes)
        client_id, secret, secret_hash, prefix = generate_client_credentials()
        entity = await self.repo.add(
            ApiKey(
                name=name,
                client_id=client_id,
                key_hash=secret_hash,
                prefix=prefix,
                scopes=scopes,
                created_by=created_by,
                expires_at=expires_at,
                ip_allowlist=ip_allowlist or [],
                rate_limit=rate_limit,
                daily_quota=daily_quota,
            )
        )
        return self._to_created(entity, secret)

    async def list(self) -> list[ApiKey]:
        return await self.repo.list_all()

    async def get(self, key_id: uuid.UUID) -> ApiKey:
        entity = await self.repo.get(key_id)
        if entity is None:
            raise EntityNotFoundError(f"client {key_id} not found")
        return entity

    async def update(self, key_id: uuid.UUID, **changes: object) -> ApiKey:
        entity = await self.get(key_id)
        if "scopes" in changes and changes["scopes"] is not None:
            changes["scopes"] = _validate_scopes(changes["scopes"])  # type: ignore[arg-type]
        for field, value in changes.items():
            if value is not None:
                setattr(entity, field, value)
        await self.repo.session.flush()
        await self.repo.session.refresh(entity)
        return entity

    async def revoke(self, key_id: uuid.UUID) -> None:
        """Soft-revoke: keep the row for audit, mark inactive + revoked_at."""
        entity = await self.get(key_id)
        entity.is_active = False
        entity.revoked_at = datetime.now(UTC)
        await self.repo.session.flush()

    async def rotate_secret(self, key_id: uuid.UUID) -> ClientCreated:
        """Issue a fresh secret for an existing client (old one stops working)."""
        entity = await self.get(key_id)
        _client_id, secret, secret_hash, prefix = generate_client_credentials()
        entity.key_hash = secret_hash
        entity.prefix = prefix
        await self.repo.session.flush()
        await self.repo.session.refresh(entity)
        return self._to_created(entity, secret)

    async def authenticate(self, client_id: str, client_secret: str) -> ApiKey:
        """Validate client-credentials for the token endpoint."""
        entity = await self.repo.get_by_client_id(client_id)
        now = datetime.now(UTC)
        if entity is None or not entity.is_usable(now):
            raise AuthenticationError("invalid_client")
        if not constant_time_eq(entity.key_hash, hash_api_key(client_secret)):
            raise AuthenticationError("invalid_client")
        await self.repo.touch(entity.id, now)
        return entity
