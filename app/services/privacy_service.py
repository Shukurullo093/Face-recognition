"""Data-protection lifecycle: consent capture, right-to-erasure, retention sweep.

Erasure is a *crypto-shred*: every face (embedding + encrypted thumbnail) is
deleted and the person's PII columns are overwritten with a tombstone, so no
biometric data or identifying field survives. The person row itself is kept as a
non-identifying tombstone (``erased_at`` set) because ``recognition_logs`` and
``audit_events`` legitimately reference its id — erasure must not rewrite
history, only remove personal data.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import Settings
from app.core.exceptions import EntityNotFoundError
from app.core.logging import get_logger
from app.models.person import ConsentStatus, Person
from app.repositories.face_repo import FaceRepository
from app.repositories.person_repo import PersonRepository
from app.services import audit_service
from app.models.audit_event import ActorType, AuditOutcome

log = get_logger(__name__)

_ERASED_TOMBSTONE = "[erased]"


class PrivacyService:
    def __init__(
        self,
        session,
        settings: Settings,
        *,
        actor: str | None = None,
        actor_type: ActorType = ActorType.USER,
        client_ip: str | None = None,
        request_id: str | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.persons = PersonRepository(session)
        self.faces = FaceRepository(session)
        self.actor = actor
        self.actor_type = actor_type
        self.client_ip = client_ip
        self.request_id = request_id

    # ---------------- Consent ----------------
    async def set_consent(
        self, person_id: uuid.UUID, status: ConsentStatus, reference: str | None
    ) -> Person:
        person = await self.persons.get(person_id)
        if person is None:
            raise EntityNotFoundError(f"Person {person_id} not found")
        person.consent_status = status
        person.consent_at = datetime.now(UTC)
        if reference is not None:
            person.consent_reference = reference
        await self.session.flush()
        await audit_service.record(
            action="consent.update",
            outcome=AuditOutcome.SUCCESS,
            actor_type=self.actor_type,
            actor_id=self.actor,
            resource_type="person",
            resource_id=str(person_id),
            client_ip=self.client_ip,
            request_id=self.request_id,
            metadata={"consent_status": status.value},
        )
        await self.session.refresh(person)
        return person

    def default_retention_until(self) -> datetime | None:
        days = self.settings.DATA_RETENTION_DAYS
        return datetime.now(UTC) + timedelta(days=days) if days > 0 else None

    # ---------------- Erasure (right to be forgotten) ----------------
    async def erase_person(self, person_id: uuid.UUID, *, reason: str = "manual") -> int:
        """Crypto-shred a person: delete all faces, tombstone PII. Returns #faces removed."""
        person = await self.persons.get(person_id)
        if person is None:
            raise EntityNotFoundError(f"Person {person_id} not found")

        faces = await self.faces.list_by_person(person_id)
        n = len(faces)
        for face in faces:
            await self.session.delete(face)

        person.full_name = _ERASED_TOMBSTONE  # bidx recomputed by event listener
        person.external_id = None
        person.meta = None
        person.is_active = False
        person.consent_status = ConsentStatus.WITHDRAWN
        person.deleted_at = datetime.now(UTC)
        person.erased_at = datetime.now(UTC)
        await self.session.flush()

        await audit_service.record(
            action="person.erase",
            outcome=AuditOutcome.SUCCESS,
            actor_type=self.actor_type,
            actor_id=self.actor,
            resource_type="person",
            resource_id=str(person_id),
            client_ip=self.client_ip,
            request_id=self.request_id,
            metadata={"faces_removed": n, "reason": reason},
        )
        log.info("person_erased", person_id=str(person_id), faces_removed=n, reason=reason)
        return n

    # ---------------- Retention sweep (storage limitation) ----------------
    async def sweep_expired(self, *, now: datetime | None = None) -> list[uuid.UUID]:
        """Erase every person whose retention_until has passed and that isn't
        already erased. Intended to run on a schedule (see scripts/retention_sweep.py)."""
        now = now or datetime.now(UTC)
        stmt = select(Person).where(
            Person.retention_until.is_not(None),
            Person.retention_until <= now,
            Person.erased_at.is_(None),
        )
        due = list((await self.session.scalars(stmt)).all())
        erased: list[uuid.UUID] = []
        for person in due:
            await self.erase_person(person.id, reason="retention_expired")
            erased.append(person.id)
        return erased
