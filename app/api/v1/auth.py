"""Auth endpoints: token issuance + user management (admin only). Audited."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import AuthServiceDep, RequestContextDep, require_admin
from app.core.exceptions import AuthenticationError
from app.models.audit_event import ActorType, AuditOutcome
from app.schemas.auth import Token, TokenPayload, UserCreate, UserRead
from app.services import audit_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/token", response_model=Token, summary="OAuth2 password login")
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    auth: AuthServiceDep,
    ctx: RequestContextDep,
) -> Token:
    try:
        token = await auth.authenticate(form.username, form.password)
    except AuthenticationError:
        await audit_service.record(
            action="auth.login",
            outcome=AuditOutcome.FAILURE,
            actor_type=ActorType.USER,
            actor_id=form.username,
            client_ip=ctx.client_ip,
            request_id=ctx.request_id,
            user_agent=ctx.user_agent,
        )
        raise
    await audit_service.record(
        action="auth.login",
        outcome=AuditOutcome.SUCCESS,
        actor_type=ActorType.USER,
        actor_id=form.username,
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
        user_agent=ctx.user_agent,
    )
    return token


@router.post(
    "/users",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
    summary="Create a user (admin only)",
)
async def create_user(
    payload: UserCreate,
    auth: AuthServiceDep,
    ctx: RequestContextDep,
    admin: TokenPayload = Depends(require_admin),
) -> UserRead:
    user = await auth.create_user(payload)
    await audit_service.record(
        action="user.create",
        outcome=AuditOutcome.SUCCESS,
        actor_type=ActorType.USER,
        actor_id=admin.sub,
        actor_role=admin.role.value,
        resource_type="user",
        resource_id=str(user.id),
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
        user_agent=ctx.user_agent,
        metadata={"username": payload.username, "role": payload.role.value},
    )
    return UserRead(
        id=str(user.id), username=user.username, role=user.role, is_active=user.is_active
    )
