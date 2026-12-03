"""Audit trail schemas."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field

from app.models.audit_event import ActorType, AuditOutcome
from app.schemas.common import ORMModel


class AuditEventRead(ORMModel):
    id: uuid.UUID
    seq: int
    occurred_at: datetime
    actor_type: ActorType
    actor_id: str | None
    actor_role: str | None
    action: str
    resource_type: str | None
    resource_id: str | None
    outcome: AuditOutcome
    client_ip: str | None
    request_id: str | None
    metadata: dict[str, Any] | None = Field(default=None, validation_alias="meta")


class ChainVerifyResponse(ORMModel):
    ok: bool
    checked: int
    broken_seq: int | None = None
    detail: str | None = None
