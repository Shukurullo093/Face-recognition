"""Person entity — a real-world identity that owns one or more enrolled faces.

PII (``full_name``, ``external_id``, ``meta``) is encrypted at rest via the
``Encrypted*`` column types. Because ciphertext is not searchable, each field
that needs equality lookup also carries a deterministic HMAC *blind index*
(``*_bidx``) column, which is what repositories query and what uniqueness is
enforced on.

Data-lifecycle columns (``consent_*``, ``retention_until``, ``deleted_at``,
``erased_at``) implement consent capture and the right-to-erasure / storage-
limitation requirements (see ``app.services.privacy_service``).
"""
from __future__ import annotations

import enum
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, Enum, String, event
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.crypto import blind_index
from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.db.encrypted_types import EncryptedJSON, EncryptedString

if TYPE_CHECKING:
    from app.models.face import Face


class ConsentStatus(str, enum.Enum):
    UNKNOWN = "unknown"      # legacy / not captured
    GRANTED = "granted"      # subject consented to biometric processing
    WITHHELD = "withheld"    # consent explicitly not given
    WITHDRAWN = "withdrawn"  # consent later revoked (triggers erasure eligibility)


class Person(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "persons"

    # --- PII, encrypted at rest ---
    # External/business identifier supplied by the caller (e.g. employee id).
    external_id: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    # Blind index of external_id: enforces uniqueness + enables exact lookup.
    external_id_bidx: Mapped[str | None] = mapped_column(
        String(64), unique=True, index=True, nullable=True
    )
    full_name: Mapped[str] = mapped_column(EncryptedString, nullable=False)
    # Blind index of full_name: enables find-or-create-by-name (non-unique).
    full_name_bidx: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    meta: Mapped[dict[str, Any] | None] = mapped_column("metadata", EncryptedJSON, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    # --- Consent & data lifecycle ---
    consent_status: Mapped[ConsentStatus] = mapped_column(
        Enum(
            ConsentStatus,
            name="consent_status",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=ConsentStatus.UNKNOWN,
        server_default=ConsentStatus.UNKNOWN.value,
    )
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A non-PII reference to the consent record (form id, ticket, signature id).
    consent_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Horizon past which the record should be crypto-shredded by the retention sweep.
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Soft-delete / erasure tombstone markers.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    faces: Mapped[list["Face"]] = relationship(
        back_populates="person",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


# Keep the blind-index columns in lock-step with their (encrypted) source fields
# on every write path — ORM create, update, bulk find-or-create — so equality
# lookups and the external_id uniqueness constraint never go stale.
@event.listens_for(Person, "before_insert")
@event.listens_for(Person, "before_update")
def _sync_person_blind_indexes(mapper, connection, target: "Person") -> None:  # noqa: ANN001
    target.full_name_bidx = blind_index(target.full_name) if target.full_name else None
    target.external_id_bidx = (
        blind_index(target.external_id) if target.external_id else None
    )
