"""Person CRUD endpoints — audited, consent-aware, erasure via crypto-shred."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import (
    CurrentUser,
    DBDep,
    PrivacyServiceDep,
    RequestContextDep,
    SettingsDep,
    require_operator,
    require_viewer,
)
from app.core.exceptions import EntityConflictError, EntityNotFoundError
from app.models.audit_event import ActorType, AuditOutcome
from app.models.person import Person
from app.repositories.person_repo import PersonRepository
from app.schemas.person import (
    ConsentUpdate,
    PersonCreate,
    PersonRead,
    PersonUpdate,
)
from app.services import audit_service

router = APIRouter(prefix="/persons", tags=["persons"])


async def _audit(action, outcome, user, ctx, person_id, **meta):
    await audit_service.record(
        action=action,
        outcome=outcome,
        actor_type=ActorType.USER,
        actor_id=user.sub,
        actor_role=user.role.value,
        resource_type="person",
        resource_id=str(person_id),
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
        user_agent=ctx.user_agent,
        metadata=meta or None,
    )


@router.post(
    "",
    response_model=PersonRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operator)],
    summary="Create a person",
)
async def create_person(
    payload: PersonCreate,
    db: DBDep,
    settings: SettingsDep,
    user: CurrentUser,
    ctx: RequestContextDep,
) -> Person:
    repo = PersonRepository(db)
    if payload.external_id and await repo.get_by_external_id(payload.external_id):
        raise EntityConflictError(f"external_id '{payload.external_id}' already exists")
    retention = (
        datetime.now(UTC) + timedelta(days=settings.DATA_RETENTION_DAYS)
        if settings.DATA_RETENTION_DAYS > 0
        else None
    )
    person = await repo.add(
        Person(
            full_name=payload.full_name,
            external_id=payload.external_id,
            meta=payload.metadata,
            consent_status=payload.consent_status,
            consent_at=datetime.now(UTC) if payload.consent_reference else None,
            consent_reference=payload.consent_reference,
            retention_until=retention,
        )
    )
    await _audit("person.create", AuditOutcome.SUCCESS, user, ctx, person.id)
    return person


@router.get(
    "",
    response_model=list[PersonRead],
    dependencies=[Depends(require_viewer)],
    summary="List persons (excludes erased tombstones)",
)
async def list_persons(
    db: DBDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[Person]:
    return await PersonRepository(db).list_visible(limit=limit, offset=offset)


@router.get(
    "/{person_id}",
    response_model=PersonRead,
    dependencies=[Depends(require_viewer)],
    summary="Get a person",
)
async def get_person(person_id: uuid.UUID, db: DBDep) -> Person:
    person = await PersonRepository(db).get(person_id)
    if person is None:
        raise EntityNotFoundError(f"Person {person_id} not found")
    return person


@router.patch(
    "/{person_id}",
    response_model=PersonRead,
    dependencies=[Depends(require_operator)],
    summary="Update a person",
)
async def update_person(
    person_id: uuid.UUID,
    payload: PersonUpdate,
    db: DBDep,
    user: CurrentUser,
    ctx: RequestContextDep,
) -> Person:
    repo = PersonRepository(db)
    person = await repo.get(person_id)
    if person is None:
        raise EntityNotFoundError(f"Person {person_id} not found")
    data = payload.model_dump(exclude_unset=True)
    if "external_id" in data and data["external_id"] and data["external_id"] != person.external_id:
        if await repo.get_by_external_id(data["external_id"]):
            raise EntityConflictError(f"external_id '{data['external_id']}' already exists")
    if "metadata" in data:
        person.meta = data.pop("metadata")
    for field, value in data.items():
        setattr(person, field, value)
    await db.flush()
    await db.refresh(person)
    await _audit("person.update", AuditOutcome.SUCCESS, user, ctx, person_id, fields=list(data.keys()))
    return person


@router.patch(
    "/{person_id}/consent",
    response_model=PersonRead,
    dependencies=[Depends(require_operator)],
    summary="Capture or change a subject's consent",
)
async def update_consent(
    person_id: uuid.UUID,
    payload: ConsentUpdate,
    privacy: PrivacyServiceDep,
) -> Person:
    return await privacy.set_consent(person_id, payload.consent_status, payload.consent_reference)


@router.delete(
    "/{person_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    response_model=None,
    dependencies=[Depends(require_operator)],
    summary="Erase a person (right to be forgotten): crypto-shred all biometric data",
)
async def delete_person(person_id: uuid.UUID, privacy: PrivacyServiceDep) -> None:
    await privacy.erase_person(person_id, reason="manual")
