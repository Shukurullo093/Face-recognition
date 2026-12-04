"""Person repository.

PII columns are encrypted (non-searchable), so equality lookups go through the
deterministic blind-index columns instead of the plaintext values.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ColumnElement, delete, func, select

from app.core.crypto import blind_index
from app.models.face import Face
from app.models.person import ConsentStatus, Person
from app.repositories.base import BaseRepository


class PersonRepository(BaseRepository[Person]):
    model = Person

    async def count(self) -> int:
        return await self.session.scalar(select(func.count()).select_from(Person)) or 0

    # ---------------- Filtered bulk delete ----------------
    @staticmethod
    def _bulk_conditions(
        *,
        person_ids: list[uuid.UUID] | None,
        created_before: datetime | None,
        created_after: datetime | None,
        consent_status: list[ConsentStatus] | None,
        is_active: bool | None,
    ) -> list[ColumnElement[bool]]:
        """Build the AND-combined WHERE conditions for a person bulk delete."""
        conds: list[ColumnElement[bool]] = []
        if person_ids:
            conds.append(Person.id.in_(person_ids))
        if created_before is not None:
            conds.append(Person.created_at < created_before)
        if created_after is not None:
            conds.append(Person.created_at >= created_after)
        if consent_status:
            conds.append(Person.consent_status.in_(consent_status))
        if is_active is not None:
            conds.append(Person.is_active.is_(is_active))
        return conds

    async def count_matching(self, conds: list[ColumnElement[bool]]) -> int:
        stmt = select(func.count()).select_from(Person).where(*conds)
        return await self.session.scalar(stmt) or 0

    async def count_faces_of_matching(self, conds: list[ColumnElement[bool]]) -> int:
        """How many faces would cascade-delete with the matched persons."""
        subq = select(Person.id).where(*conds)
        stmt = select(func.count()).select_from(Face).where(Face.person_id.in_(subq))
        return await self.session.scalar(stmt) or 0

    async def bulk_delete(self, conds: list[ColumnElement[bool]]) -> int:
        """Hard-delete every person matching ``conds``; faces cascade at the DB
        level (FK ON DELETE CASCADE). Returns the number of persons removed."""
        stmt = delete(Person).where(*conds).execution_options(synchronize_session=False)
        result = await self.session.execute(stmt)
        await self.session.flush()
        return result.rowcount or 0

    async def list_visible(self, limit: int = 100, offset: int = 0) -> list[Person]:
        """Persons that have not been erased, newest first."""
        stmt = (
            select(Person)
            .where(Person.deleted_at.is_(None))
            .order_by(Person.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self.session.scalars(stmt)).all())

    async def get_by_external_id(self, external_id: str) -> Person | None:
        stmt = select(Person).where(Person.external_id_bidx == blind_index(external_id))
        return await self.session.scalar(stmt)

    async def get_by_name(self, full_name: str) -> Person | None:
        stmt = (
            select(Person)
            .where(Person.full_name_bidx == blind_index(full_name))
            .limit(1)
        )
        return await self.session.scalar(stmt)
