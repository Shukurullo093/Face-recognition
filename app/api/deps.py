"""FastAPI dependencies: DB session, current user, RBAC, service factories.

This module is the Composition Root — it wires concrete repositories and the
shared ML pipeline into services via DI, so business code stays decoupled.
"""
from __future__ import annotations

import ipaddress
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings, settings as _settings
from app.core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    RateLimitExceededError,
)
from app.core.rate_limit import (
    build_key_rate_limiter,
    enroll_rate_limiter,
    external_rate_limiter,
    parse_rate,
)
from app.core.security import Role, decode_access_token, hash_api_key
from app.db.session import get_db
from app.models.api_key import ApiKey
from app.models.audit_event import ActorType, AuditOutcome
from app.recognition.pipeline import RecognitionPipeline
from app.repositories.api_key_repo import ApiKeyRepository
from app.repositories.face_repo import FaceRepository
from app.repositories.log_repo import RecognitionLogRepository
from app.repositories.person_repo import PersonRepository
from app.repositories.user_repo import UserRepository
from app.schemas.auth import TokenPayload
from app.services import audit_service
from app.services.api_key_service import ApiKeyService
from app.services.auth_service import AuthService
from app.services.bulk_import_service import BulkImportService
from app.services.privacy_service import PrivacyService
from app.services.recognition_service import RecognitionService

# Per-client daily-quota counters (24h fixed window), Redis-backed when available.
quota_limiter = build_key_rate_limiter()

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{get_settings().API_V1_PREFIX}/auth/token")

SettingsDep = Annotated[Settings, Depends(get_settings)]
DBDep = Annotated[AsyncSession, Depends(get_db)]


# ---------- shared singletons ----------
def get_pipeline(request: Request) -> RecognitionPipeline:
    """The heavy ML pipeline, built once in the lifespan handler."""
    pipeline = getattr(request.app.state, "pipeline", None)
    if pipeline is None:  # pragma: no cover - defensive
        raise RuntimeError("Recognition pipeline not initialised")
    return pipeline


PipelineDep = Annotated[RecognitionPipeline, Depends(get_pipeline)]


# ---------- auth ----------
async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> TokenPayload:
    payload = decode_access_token(token)
    sub = payload.get("sub")
    role = payload.get("role")
    if not sub or not role:
        raise AuthenticationError("Malformed token payload")
    return TokenPayload(sub=sub, role=Role(role))


CurrentUser = Annotated[TokenPayload, Depends(get_current_user)]


def require_role(minimum: Role) -> Callable[[TokenPayload], TokenPayload]:
    """Dependency factory enforcing a minimum RBAC level."""

    async def _checker(user: CurrentUser) -> TokenPayload:
        if not user.role.satisfies(minimum):
            raise AuthorizationError(
                f"Requires '{minimum.value}' role or higher (you have '{user.role.value}')"
            )
        return user

    return _checker


require_viewer = require_role(Role.VIEWER)
require_operator = require_role(Role.OPERATOR)
require_admin = require_role(Role.ADMIN)


# ---------- service factories (DI) ----------
def get_auth_service(db: DBDep, settings: SettingsDep) -> AuthService:
    return AuthService(UserRepository(db), settings)


def get_recognition_service(
    request: Request,
    db: DBDep,
    settings: SettingsDep,
    pipeline: PipelineDep,
    user: CurrentUser,
) -> RecognitionService:
    return RecognitionService(
        pipeline=pipeline,
        person_repo=PersonRepository(db),
        face_repo=FaceRepository(db, ef_search=settings.HNSW_EF_SEARCH),
        log_repo=RecognitionLogRepository(db),
        settings=settings,
        actor=user.sub,
        client_ip=request.client.host if request.client else None,
    )


def get_bulk_import_service(settings: SettingsDep, pipeline: PipelineDep) -> BulkImportService:
    return BulkImportService(pipeline=pipeline, settings=settings)


def get_api_key_service(db: DBDep) -> ApiKeyService:
    return ApiKeyService(ApiKeyRepository(db))


# ---------- request context (correlation id / ip / user agent) ----------
@dataclass(slots=True)
class RequestContext:
    request_id: str | None
    client_ip: str | None
    user_agent: str | None


def get_request_context(request: Request) -> RequestContext:
    return RequestContext(
        request_id=getattr(request.state, "request_id", None),
        client_ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


RequestContextDep = Annotated[RequestContext, Depends(get_request_context)]


def get_privacy_service(
    request: Request, db: DBDep, settings: SettingsDep, user: CurrentUser
) -> PrivacyService:
    ctx = get_request_context(request)
    return PrivacyService(
        db,
        settings,
        actor=user.sub,
        actor_type=ActorType.USER,
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
    )


PrivacyServiceDep = Annotated[PrivacyService, Depends(get_privacy_service)]


# ---------- 3rd-party OAuth2 client auth (scoped) ----------
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_bearer_scheme = HTTPBearer(auto_error=False)


def _ip_allowed(client_ip: str | None, allowlist: list[str]) -> bool:
    """True if the source IP is permitted. Empty allowlist = allow any."""
    if not allowlist:
        return True
    if not client_ip:
        return False
    try:
        ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for entry in allowlist:
        try:
            if ip in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            if entry == client_ip:
                return True
    return False


async def _authorize_client(
    entity: ApiKey | None,
    request: Request,
    required_scope: str,
    *,
    token_scopes: set[str] | None,
    method: str,
    repo: ApiKeyRepository,
) -> None:
    """Enforce usability, scope, IP allowlist, per-client rate limit and daily
    quota. Every denial is written to the tamper-evident audit trail."""
    ctx = get_request_context(request)
    now = datetime.now(UTC)

    async def _deny(exc: Exception, reason: str) -> None:
        await audit_service.record(
            action=f"external.{required_scope}",
            outcome=AuditOutcome.DENIED,
            actor_type=ActorType.CLIENT,
            actor_id=(entity.client_id if entity else None),
            resource_type="external",
            client_ip=ctx.client_ip,
            request_id=ctx.request_id,
            user_agent=ctx.user_agent,
            metadata={"reason": reason, "auth": method},
        )
        raise exc

    if entity is None or not entity.is_usable(now):
        await _deny(AuthenticationError("invalid, expired or revoked client"), "invalid_client")
    granted = set(entity.scopes or [])  # type: ignore[union-attr]
    # A bearer token may carry a subset of the client's scopes (least privilege).
    effective = granted & token_scopes if token_scopes is not None else granted
    if required_scope not in effective:
        await _deny(
            AuthorizationError(f"client lacks required scope '{required_scope}'"),
            "insufficient_scope",
        )
    if not _ip_allowed(ctx.client_ip, entity.ip_allowlist):  # type: ignore[union-attr]
        await _deny(AuthorizationError("source IP not in allowlist"), "ip_not_allowed")
    limit, window = parse_rate(entity.rate_limit or _settings.EXTERNAL_RATE_LIMIT)  # type: ignore[union-attr]
    if not external_rate_limiter.allow(str(entity.id), limit, window):  # type: ignore[union-attr]
        await _deny(
            RateLimitExceededError(f"client rate limit exceeded ({limit}/{int(window)}s)"),
            "rate_limited",
        )
    if entity.daily_quota:  # type: ignore[union-attr]
        qkey = f"quota:{entity.client_id}:{now.date().isoformat()}"  # type: ignore[union-attr]
        if not quota_limiter.allow(qkey, int(entity.daily_quota), 86400.0):  # type: ignore[union-attr]
            await _deny(RateLimitExceededError("daily quota exceeded"), "quota_exceeded")
    await repo.touch(entity.id, now)  # type: ignore[union-attr]


def require_client(required_scope: str) -> Callable[..., object]:
    """Dependency factory: authenticate a 3rd-party client (OAuth2 bearer token,
    or legacy X-API-Key) and require ``required_scope``."""

    async def _dep(
        request: Request,
        db: DBDep,
        creds: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)] = None,
        api_key: Annotated[str | None, Security(_api_key_header)] = None,
    ) -> ApiKey:
        repo = ApiKeyRepository(db)
        entity: ApiKey | None = None
        token_scopes: set[str] | None = None
        if creds is not None:
            method = "bearer"
            payload = decode_access_token(creds.credentials)
            if payload.get("token_type") != "client":
                raise AuthenticationError("bearer token is not a client-credentials token")
            entity = await repo.get_by_client_id(payload.get("sub") or "")
            token_scopes = set((payload.get("scope") or "").split())
        elif api_key:
            method = "apikey"
            entity = await repo.get_active_by_hash(hash_api_key(api_key))
        else:
            raise AuthenticationError(
                "missing credentials: send an OAuth2 Bearer token or X-API-Key"
            )
        await _authorize_client(
            entity, request, required_scope, token_scopes=token_scopes, method=method, repo=repo
        )
        return entity  # type: ignore[return-value]

    return _dep


def enforce_enroll_rate_limit(request: Request) -> None:
    """Per-IP limit for /faces/enroll, separate (and higher) than the global limit
    so the client's sequential bulk-import loop isn't throttled by it."""
    from slowapi.util import get_remote_address

    limit, window = parse_rate(_settings.ENROLL_RATE_LIMIT)
    if not enroll_rate_limiter.allow(get_remote_address(request), limit, window):
        raise RateLimitExceededError(f"Enroll rate limit exceeded ({_settings.ENROLL_RATE_LIMIT})")


def _external_service(
    request: Request,
    db: AsyncSession,
    settings: Settings,
    pipeline: RecognitionPipeline,
    client: ApiKey,
) -> RecognitionService:
    return RecognitionService(
        pipeline=pipeline,
        person_repo=PersonRepository(db),
        face_repo=FaceRepository(db, ef_search=settings.HNSW_EF_SEARCH),
        log_repo=RecognitionLogRepository(db),
        settings=settings,
        actor=f"client:{client.client_id}",
        client_ip=request.client.host if request.client else None,
    )


def get_external_search_service(
    request: Request,
    db: DBDep,
    settings: SettingsDep,
    pipeline: PipelineDep,
    client: Annotated[ApiKey, Depends(require_client("identify"))],
) -> RecognitionService:
    return _external_service(request, db, settings, pipeline, client)


def get_external_enroll_service(
    request: Request,
    db: DBDep,
    settings: SettingsDep,
    pipeline: PipelineDep,
    client: Annotated[ApiKey, Depends(require_client("enroll"))],
) -> RecognitionService:
    return _external_service(request, db, settings, pipeline, client)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
RecognitionServiceDep = Annotated[RecognitionService, Depends(get_recognition_service)]
BulkImportServiceDep = Annotated[BulkImportService, Depends(get_bulk_import_service)]
ApiKeyServiceDep = Annotated[ApiKeyService, Depends(get_api_key_service)]
ExternalSearchServiceDep = Annotated[
    RecognitionService, Depends(get_external_search_service)
]
ExternalEnrollServiceDep = Annotated[
    RecognitionService, Depends(get_external_enroll_service)
]
