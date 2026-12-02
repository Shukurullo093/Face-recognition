"""OAuth2 client (API key) management — admin only, fully audited."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import ApiKeyServiceDep, RequestContextDep, require_admin
from app.core.config import settings
from app.models.audit_event import ActorType, AuditOutcome
from app.schemas.api_key import (
    ClientCreate,
    ClientCreated,
    ClientRead,
    ClientUpdate,
)
from app.schemas.auth import TokenPayload
from app.services import audit_service

router = APIRouter(prefix="/api-keys", tags=["api-keys"], dependencies=[Depends(require_admin)])


async def _audit(action: str, actor: str | None, ctx: RequestContextDep, resource_id: str, **meta):
    await audit_service.record(
        action=action,
        outcome=AuditOutcome.SUCCESS,
        actor_type=ActorType.USER,
        actor_id=actor,
        resource_type="oauth_client",
        resource_id=resource_id,
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
        user_agent=ctx.user_agent,
        metadata=meta or None,
    )


@router.post(
    "",
    response_model=ClientCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Create an OAuth2 client (client_id + secret returned once)",
)
async def create_client(
    payload: ClientCreate,
    service: ApiKeyServiceDep,
    ctx: RequestContextDep,
    admin: TokenPayload = Depends(require_admin),
) -> ClientCreated:
    scopes = payload.scopes or settings.oauth_default_scopes_list
    created = await service.create(
        payload.name,
        scopes=scopes,
        created_by=admin.sub,
        expires_at=payload.expires_at,
        ip_allowlist=payload.ip_allowlist,
        rate_limit=payload.rate_limit,
        daily_quota=payload.daily_quota,
    )
    await _audit("client.create", admin.sub, ctx, str(created.id), scopes=scopes, name=payload.name)
    return created


@router.get("", response_model=list[ClientRead], summary="List OAuth2 clients (secrets masked)")
async def list_clients(service: ApiKeyServiceDep) -> list:
    return await service.list()


@router.get("/{key_id}", response_model=ClientRead, summary="Get one client")
async def get_client(key_id: uuid.UUID, service: ApiKeyServiceDep):
    return await service.get(key_id)


@router.patch("/{key_id}", response_model=ClientRead, summary="Update scopes / expiry / limits")
async def update_client(
    key_id: uuid.UUID,
    payload: ClientUpdate,
    service: ApiKeyServiceDep,
    ctx: RequestContextDep,
    admin: TokenPayload = Depends(require_admin),
):
    entity = await service.update(key_id, **payload.model_dump(exclude_unset=True))
    await _audit(
        "client.update", admin.sub, ctx, str(key_id),
        changes=payload.model_dump(exclude_unset=True, mode="json"),
    )
    return entity


@router.post("/{key_id}/rotate", response_model=ClientCreated, summary="Rotate the client secret")
async def rotate_client_secret(
    key_id: uuid.UUID,
    service: ApiKeyServiceDep,
    ctx: RequestContextDep,
    admin: TokenPayload = Depends(require_admin),
) -> ClientCreated:
    created = await service.rotate_secret(key_id)
    await _audit("client.rotate_secret", admin.sub, ctx, str(key_id))
    return created


@router.delete(
    "/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    response_model=None,
    summary="Revoke a client (soft — kept for audit)",
)
async def revoke_client(
    key_id: uuid.UUID,
    service: ApiKeyServiceDep,
    ctx: RequestContextDep,
    admin: TokenPayload = Depends(require_admin),
) -> None:
    await service.revoke(key_id)
    await _audit("client.revoke", admin.sub, ctx, str(key_id))
