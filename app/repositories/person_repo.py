"""Person repository.

PII columns are encrypted (non-searchable), so equality lookups go through the
deterministic blind-index columns instead of the plaintext values.
"""
from __future__ import annotations

from sqlalchemy import func, select

from app.core.crypto import blind_index
from app.models.person import Person
from app.repositories.base import BaseRepository


class PersonRepository(BaseRepository[Person]):
    model = Person

    async def count(self) -> int:
        return await self.session.scalar(select(func.count()).select_from(Person)) or 0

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
