"""Person request/response schemas."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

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


class PersonBulkDeleteFilter(BaseModel):
    """Criteria for a filtered bulk *hard* delete of persons (cascades to faces).

    At least one criterion must be set — an all-empty filter is rejected so the
    endpoint can never silently mean "delete every person". Criteria combine
    with AND; ``consent_status`` and ``person_ids`` are match-any within
    themselves.
    """

    person_ids: list[uuid.UUID] | None = Field(
        default=None, description="Delete exactly these persons (match-any)."
    )
    created_before: datetime | None = Field(
        default=None, description="Only persons created strictly before this time."
    )
    created_after: datetime | None = Field(
        default=None, description="Only persons created at or after this time."
    )
    consent_status: list[ConsentStatus] | None = Field(
        default=None, description="Only persons whose consent is one of these."
    )
    is_active: bool | None = Field(
        default=None, description="Only active (true) or only inactive (false) persons."
    )

    @model_validator(mode="after")
    def _require_at_least_one(self) -> "PersonBulkDeleteFilter":
        if not any(
            v not in (None, [])
            for v in (
                self.person_ids,
                self.created_before,
                self.created_after,
                self.consent_status,
                self.is_active,
            )
        ):
            raise ValueError("at least one filter criterion is required")
        return self
