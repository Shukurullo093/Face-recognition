"""3rd-party (OAuth2-authenticated) endpoints.

Auth: an OAuth2 client-credentials Bearer token (from ``/oauth/token``), or the
legacy ``X-API-Key`` header for identify-only callers. Capabilities are gated by
scope — ``identify`` for 1:N search, ``enroll`` for registration — and enforced,
together with IP allowlist / rate / quota, inside the ``require_client`` deps.

``/search`` returns at most the single best match above the recognition
threshold (``matched`` false when no face is detected or nothing clears it).
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, UploadFile, status

from app.api.deps import (
    ExternalEnrollServiceDep,
    ExternalSearchServiceDep,
    RequestContextDep,
)
from app.core.exceptions import InvalidImageError
from app.models.audit_event import ActorType, AuditOutcome
from app.models.person import ConsentStatus
from app.schemas.api_key import ExternalSearchResponse
from app.schemas.face import FaceRegisterResponse
from app.services import audit_service

router = APIRouter(prefix="/external", tags=["external"])

_MAX_IMAGE_BYTES = 15 * 1024 * 1024


async def _read_image(image: UploadFile) -> bytes:
    if image.content_type and not image.content_type.startswith("image/"):
        raise InvalidImageError(f"Unsupported content type: {image.content_type}")
    data = await image.read()
    if not data:
        raise InvalidImageError("Empty image upload")
    if len(data) > _MAX_IMAGE_BYTES:
        raise InvalidImageError("Image exceeds 15 MB limit")
    return data


@router.post(
    "/search",
    response_model=ExternalSearchResponse,
    summary="1:N identify — top-1 match (scope: identify)",
)
async def external_search(
    service: ExternalSearchServiceDep,
    image: Annotated[UploadFile, File()],
) -> ExternalSearchResponse:
    data = await _read_image(image)
    return await service.identify_top1(data)


@router.post(
    "/enroll",
    response_model=FaceRegisterResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Enroll a face for a (new or existing) person (scope: enroll)",
)
async def external_enroll(
    service: ExternalEnrollServiceDep,
    ctx: RequestContextDep,
    image: Annotated[UploadFile, File()],
    full_name: Annotated[str, Form()],
    external_id: Annotated[str | None, Form()] = None,
    consent_granted: Annotated[bool, Form()] = False,
) -> FaceRegisterResponse:
    data = await _read_image(image)
    result = await service.enroll_external(
        data,
        full_name=full_name,
        external_id=external_id,
        consent_status=ConsentStatus.GRANTED if consent_granted else ConsentStatus.UNKNOWN,
    )
    await audit_service.record(
        action="external.enroll",
        outcome=AuditOutcome.SUCCESS,
        actor_type=ActorType.CLIENT,
        resource_type="face",
        resource_id=str(result.face_id),
        client_ip=ctx.client_ip,
        request_id=ctx.request_id,
        user_agent=ctx.user_agent,
        metadata={"person_id": str(result.person_id), "external_id": external_id},
    )
    return result
