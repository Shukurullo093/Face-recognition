"""Audit trail query, integrity verification and export (admin only)."""
from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from app.api.deps import DBDep, require_admin
from app.schemas.audit import AuditEventRead, ChainVerifyResponse
from app.services.audit_service import AuditQueryService

router = APIRouter(prefix="/audit", tags=["audit"], dependencies=[Depends(require_admin)])


@router.get("/events", response_model=list[AuditEventRead], summary="Query audit events")
async def list_events(
    db: DBDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    action: Annotated[str | None, Query()] = None,
    actor_id: Annotated[str | None, Query()] = None,
    outcome: Annotated[str | None, Query()] = None,
    resource_id: Annotated[str | None, Query()] = None,
) -> list:
    return await AuditQueryService(db).list(
        limit=limit,
        offset=offset,
        action=action,
        actor_id=actor_id,
        outcome=outcome,
        resource_id=resource_id,
    )


@router.get("/verify", response_model=ChainVerifyResponse, summary="Verify hash-chain integrity")
async def verify_chain(db: DBDep) -> dict:
    return await AuditQueryService(db).verify_chain()


@router.get("/export", summary="Export the full audit chain as NDJSON (one event per line)")
async def export_events(db: DBDep) -> StreamingResponse:
    service = AuditQueryService(db)

    async def _stream():
        async for ev in service.iter_chronological():
            row = {
                "seq": ev.seq,
                "occurred_at": ev.occurred_at.isoformat(),
                "actor_type": ev.actor_type.value,
                "actor_id": ev.actor_id,
                "actor_role": ev.actor_role,
                "action": ev.action,
                "resource_type": ev.resource_type,
                "resource_id": ev.resource_id,
                "outcome": ev.outcome.value,
                "client_ip": ev.client_ip,
                "request_id": ev.request_id,
                "user_agent": ev.user_agent,
                "metadata": ev.meta,
                "prev_hash": ev.prev_hash,
                "hash": ev.hash,
            }
            yield json.dumps(row, separators=(",", ":")) + "\n"

    return StreamingResponse(
        _stream(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": "attachment; filename=audit_export.ndjson"},
    )
