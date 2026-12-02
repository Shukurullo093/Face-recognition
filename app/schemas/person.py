"""Person request/response schemas."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models.person import ConsentStatus
from app.schemas.common import ORMModel


class PersonCreate(BaseModel):
    full_name: str = Field(min_length=1, max_length=255)
    external_id: str | None = Field(default=None, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)
    consent_status: ConsentStatus = ConsentStatus.UNKNOWN
    consent_reference: str | None = Field(default=None, max_length=255)


class PersonUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    external_id: str | None = Field(default=None, max_length=128)
    metadata: dict[str, Any] | None = None
    is_active: bool | None = None


class PersonRead(ORMModel):
    id: uuid.UUID
    external_id: str | None
    full_name: str
    metadata: dict[str, Any] = Field(default_factory=dict, validation_alias="meta")
    is_active: bool
    consent_status: ConsentStatus
    retention_until: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("metadata", mode="before")
    @classmethod
    def _none_to_empty(cls, v: Any) -> Any:
        return {} if v is None else v


class ConsentUpdate(BaseModel):
    """Capture or change a subject's consent for biometric processing."""

    consent_status: ConsentStatus
    consent_reference: str | None = Field(default=None, max_length=255)
