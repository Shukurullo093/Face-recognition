"""OAuth2 client-credentials token endpoint for 3rd-party machine clients.

A client POSTs its ``client_id`` + ``client_secret`` here and receives a
short-lived, scoped Bearer JWT, which it then presents to the ``/external/*``
endpoints. Scopes are intersected with what the client was granted, so a client
can request a *subset* of its privileges (least privilege) but never more.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form

from app.api.deps import ApiKeyServiceDep, RequestContextDep
from app.core.config import settings
from app.core.exceptions import AuthenticationError, AuthorizationError, DomainError
from app.core.security import create_client_token
from app.models.audit_event import ActorType, AuditOutcome
from app.schemas.api_key import TokenResponse
from app.services import audit_service

router = APIRouter(prefix="/oauth", tags=["oauth"])


class UnsupportedGrantError(DomainError):
    status_code = 400
    code = "unsupported_grant_type"


@router.post("/token", response_model=TokenResponse, summary="OAuth2 client-credentials grant")
async def issue_token(
    service: ApiKeyServiceDep,
    ctx: RequestContextDep,
    grant_type: Annotated[str, Form()],
    client_id: Annotated[str, Form()],
    client_secret: Annotated[str, Form()],
    scope: Annotated[str | None, Form()] = None,
) -> TokenResponse:
    if grant_type != "client_credentials":
        raise UnsupportedGrantError("only grant_type=client_credentials is supported")

    try:
        client = await service.authenticate(client_id, client_secret)
    except AuthenticationError:
        await audit_service.record(
            action="oauth.token",
            outcome=AuditOutcome.FAILURE,
            actor_type=ActorType.CLIENT,
            actor_id=client_id,
            client_ip=ctx.client_ip,
            request_id=ctx.request_id,
            user_agent=ctx.user_agent,
            metadata={"reason": "invalid_client"},
        )
        raise

    granted = set(client.scopes or [])
    requested = set(scope.split()) if scope else granted
    effective = sorted(granted & requested)
    if not effective:
        await audit_service.record(
            action="oauth.token",
            outcome=AuditOutcome.DENIED,
            actor_type=ActorType.CLIENT,
            actor_id=client.client_id,
            client_ip=ctx.client_ip,
            request_id=ctx.request_id,
            user_agent=ctx.user_agent,
            metadata={"reason": "invalid_scope", "requested": sorted(requested)},
        )
        raise AuthorizationError("requested scope is empty or not granted to this client")

    token, expires_in = create_client_token(
        client.client_id, effective, settings.OAUTH_TOKEN_EXPIRE_MINUTES
    )
    await audit_service.record(
        action="oauth.token",
        outcome=AuditOutcome.SUCCESS,
        actor_type=ActorType.CLIENT,
        actor_id=client.client_id,
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
        user_agent=ctx.user_agent,
        metadata={"scope": effective, "expires_in": expires_in},
    )
    return TokenResponse(access_token=token, expires_in=expires_in, scope=" ".join(effective))
