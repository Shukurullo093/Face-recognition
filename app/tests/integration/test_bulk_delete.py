"""Filtered bulk hard-delete of persons and faces over the real DB.

Skipped unless RUN_DB_TESTS=1. Every filter is scoped to person_ids this test
created, so it never touches unrelated rows in the shared test database while
still exercising each filter dimension (active, consent, created_at, person).
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime

import pytest
import pytest_asyncio

from app.core.security import Role
from app.models.face import Face
from app.models.person import ConsentStatus, Person

pytestmark = pytest.mark.dbtest


@pytest_asyncio.fixture
async def seed():
    """A session factory against the test DB for inserting fixtures directly
    (bypasses the ML pipeline so we can create Face rows without an image)."""
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    created_person_ids: list[uuid.UUID] = []

    async def _person(
        name: str,
        *,
        is_active: bool = True,
        consent: ConsentStatus = ConsentStatus.GRANTED,
        created_at: datetime | None = None,
        n_faces: int = 0,
    ) -> uuid.UUID:
        # faces.is_active is a DB-trigger mirror of persons.is_active, so faces
        # created here inherit the person's active state automatically.
        async with maker() as s:
            p = Person(full_name=name, is_active=is_active, consent_status=consent)
            s.add(p)
            await s.flush()
            if created_at is not None:
                p.created_at = created_at
            vec = [0.0] * 512
            vec[0] = 1.0  # unit vector; value is irrelevant to delete logic
            for _ in range(n_faces):
                s.add(Face(person_id=p.id, embedding=vec, det_score=0.99))
            await s.commit()
            created_person_ids.append(p.id)
            return p.id

    async def _count_faces(person_id: uuid.UUID) -> int:
        from sqlalchemy import func, select

        async with maker() as s:
            return await s.scalar(
                select(func.count()).select_from(Face).where(Face.person_id == person_id)
            ) or 0

    async def _person_exists(person_id: uuid.UUID) -> bool:
        async with maker() as s:
            return (await s.get(Person, person_id)) is not None

    _person.count_faces = _count_faces  # type: ignore[attr-defined]
    _person.exists = _person_exists  # type: ignore[attr-defined]
    yield _person

    # teardown — remove anything still around (ignore already-deleted)
    from sqlalchemy import delete

    async with maker() as s:
        if created_person_ids:
            await s.execute(delete(Person).where(Person.id.in_(created_person_ids)))
            await s.commit()
    await engine.dispose()


# ----------------------------- persons -----------------------------

async def test_person_bulk_delete_by_active_scoped(db_client, auth_headers, seed):
    a = await seed("bulk-active-A", is_active=True)
    b = await seed("bulk-active-B", is_active=False)
    c = await seed("bulk-active-C", is_active=False)
    ids = [str(a), str(b), str(c)]
    flt = {"person_ids": ids, "is_active": False}

    # preview counts without deleting
    r = await db_client.post(
        "/api/v1/persons/bulk-delete/preview", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.status_code == 200, r.text
    assert r.json()["matched"] == 2 and r.json()["dry_run"] is True
    assert await seed.exists(b)  # preview changed nothing

    # real delete removes only the two inactive, leaves the active one
    r = await db_client.post(
        "/api/v1/persons/bulk-delete", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 2 and r.json()["dry_run"] is False
    assert await seed.exists(a)
    assert not await seed.exists(b)
    assert not await seed.exists(c)


async def test_person_bulk_delete_cascades_faces(db_client, auth_headers, seed):
    p = await seed("bulk-cascade", n_faces=3)
    assert await seed.count_faces(p) == 3
    flt = {"person_ids": [str(p)]}

    r = await db_client.post(
        "/api/v1/persons/bulk-delete/preview", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.json()["matched"] == 1 and r.json()["faces_affected"] == 3

    r = await db_client.post(
        "/api/v1/persons/bulk-delete", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.json()["deleted"] == 1 and r.json()["faces_affected"] == 3
    assert not await seed.exists(p)
    assert await seed.count_faces(p) == 0  # cascaded


async def test_person_bulk_delete_by_consent_scoped(db_client, auth_headers, seed):
    g = await seed("bulk-consent-granted", consent=ConsentStatus.GRANTED)
    w = await seed("bulk-consent-withdrawn", consent=ConsentStatus.WITHDRAWN)
    flt = {"person_ids": [str(g), str(w)], "consent_status": ["withdrawn"]}

    r = await db_client.post(
        "/api/v1/persons/bulk-delete", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.json()["deleted"] == 1
    assert await seed.exists(g)
    assert not await seed.exists(w)


async def test_person_bulk_delete_empty_filter_422(db_client, auth_headers):
    r = await db_client.post(
        "/api/v1/persons/bulk-delete", json={}, headers=auth_headers(Role.ADMIN)
    )
    assert r.status_code == 422


async def test_person_bulk_delete_requires_admin(db_client, auth_headers, seed):
    p = await seed("bulk-rbac")
    flt = {"person_ids": [str(p)]}
    r = await db_client.post(
        "/api/v1/persons/bulk-delete", json=flt, headers=auth_headers(Role.OPERATOR)
    )
    assert r.status_code == 403
    assert await seed.exists(p)  # untouched


# ------------------------------ faces ------------------------------

async def test_face_bulk_delete_by_active_keeps_person(db_client, auth_headers, seed):
    # faces.is_active is a DB-trigger mirror of persons.is_active (migration
    # 0004), so an "inactive face" means a face whose person is inactive.
    # Active person with 2 faces (-> active faces); inactive person with 1 face
    # (-> inactive face). Delete the active faces only.
    p_active = await seed("bulk-face-active", is_active=True, n_faces=2)
    p_inactive = await seed("bulk-face-inactive", is_active=False, n_faces=1)
    assert await seed.count_faces(p_active) == 2
    assert await seed.count_faces(p_inactive) == 1
    flt = {"person_ids": [str(p_active), str(p_inactive)], "is_active": True}

    r = await db_client.post(
        "/api/v1/faces/bulk-delete/preview", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.json()["matched"] == 2

    r = await db_client.post(
        "/api/v1/faces/bulk-delete", json=flt, headers=auth_headers(Role.ADMIN)
    )
    assert r.json()["deleted"] == 2
    assert await seed.count_faces(p_active) == 0     # active faces gone
    assert await seed.count_faces(p_inactive) == 1   # inactive face remains
    assert await seed.exists(p_active)               # persons untouched
    assert await seed.exists(p_inactive)


async def test_face_bulk_delete_empty_filter_422(db_client, auth_headers):
    r = await db_client.post(
        "/api/v1/faces/bulk-delete", json={}, headers=auth_headers(Role.ADMIN)
    )
    assert r.status_code == 422
