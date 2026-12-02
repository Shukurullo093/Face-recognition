"""DB integration tests for the production-hardening features:

- envelope encryption of PII at rest (ciphertext in the DB, plaintext via API)
- OAuth2 client-credentials: client CRUD, token issuance, scope intersection
- scope enforcement on the external endpoints (denial path, no ML needed)
- consent capture + right-to-erasure (crypto-shred tombstone)
- tamper-evident audit chain (verify passes; a forged row is detected)

Run with:  RUN_DB_TESTS=1 TEST_DATABASE_URL=postgresql+asyncpg://postgres:1234@localhost:5432/facedb_test \
           FR_SKIP_MODELS=1 pytest app/tests/integration/test_production_features.py
"""
from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.security import Role

pytestmark = pytest.mark.dbtest


@pytest_asyncio.fixture
async def raw_engine():
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"], poolclass=NullPool)
    yield engine
    await engine.dispose()


def _img():
    return {"image": ("x.jpg", b"\xff\xd8\xff\xe0nope", "image/jpeg")}


# --------------------------- encryption at rest ---------------------------
@pytest.mark.asyncio
async def test_pii_encrypted_at_rest(db_client, auth_headers, raw_engine):
    name = f"Encrypted Person {uuid.uuid4().hex[:8]}"
    r = await db_client.post(
        "/api/v1/persons",
        json={"full_name": name, "metadata": {"dept": "secret"}},
        headers=auth_headers(Role.OPERATOR),
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    # API returns plaintext...
    assert r.json()["full_name"] == name
    # ...but the database stores AES-GCM ciphertext (FRC1 magic), not the name.
    async with raw_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT full_name, full_name_bidx FROM persons WHERE id = :id"),
                {"id": pid},
            )
        ).one()
    blob = bytes(row.full_name)
    assert blob[:4] == b"FRC1"
    assert name.encode() not in blob
    assert row.full_name_bidx and len(row.full_name_bidx) == 64


# --------------------------- OAuth2 clients ---------------------------
@pytest.mark.asyncio
async def test_oauth_client_credentials_flow(db_client, auth_headers):
    # admin creates a client with both scopes
    r = await db_client.post(
        "/api/v1/api-keys",
        json={"name": "svc-a", "scopes": ["identify", "enroll"]},
        headers=auth_headers(Role.ADMIN),
    )
    assert r.status_code == 201, r.text
    created = r.json()
    client_id, secret = created["client_id"], created["client_secret"]
    assert client_id.startswith("frc_") and secret.startswith("frcs_")

    # list never leaks the secret
    r = await db_client.get("/api/v1/api-keys", headers=auth_headers(Role.ADMIN))
    assert all("client_secret" not in c for c in r.json())

    # exchange credentials for a scoped token
    r = await db_client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        },
    )
    assert r.status_code == 200, r.text
    tok = r.json()
    assert tok["token_type"] == "Bearer" and tok["access_token"]
    assert set(tok["scope"].split()) == {"identify", "enroll"}

    # least privilege: request only a subset
    r = await db_client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
            "scope": "identify",
        },
    )
    assert r.json()["scope"] == "identify"

    # wrong secret is rejected
    r = await db_client.post(
        "/api/v1/oauth/token",
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": "x"},
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_revoked_client_cannot_get_token(db_client, auth_headers):
    r = await db_client.post(
        "/api/v1/api-keys",
        json={"name": "svc-revoke", "scopes": ["identify"]},
        headers=auth_headers(Role.ADMIN),
    )
    created = r.json()
    await db_client.delete(f"/api/v1/api-keys/{created['id']}", headers=auth_headers(Role.ADMIN))
    r = await db_client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": created["client_id"],
            "client_secret": created["client_secret"],
        },
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_enroll_scope_enforced_on_external(db_client, auth_headers):
    # identify-only client
    r = await db_client.post(
        "/api/v1/api-keys",
        json={"name": "svc-identify", "scopes": ["identify"]},
        headers=auth_headers(Role.ADMIN),
    )
    c = r.json()
    tok = (
        await db_client.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": c["client_id"],
                "client_secret": c["client_secret"],
            },
        )
    ).json()["access_token"]
    # enroll is denied (403) before any ML runs
    r = await db_client.post(
        "/api/v1/external/enroll",
        files=_img(),
        data={"full_name": "x"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r.status_code == 403
    assert "scope" in r.json()["error"]["message"]


# --------------------------- consent + erasure ---------------------------
@pytest.mark.asyncio
async def test_consent_and_erasure(db_client, auth_headers, raw_engine):
    r = await db_client.post(
        "/api/v1/persons",
        json={"full_name": f"Erasable {uuid.uuid4().hex[:8]}"},
        headers=auth_headers(Role.OPERATOR),
    )
    pid = r.json()["id"]

    # capture consent
    r = await db_client.patch(
        f"/api/v1/persons/{pid}/consent",
        json={"consent_status": "granted", "consent_reference": "form-42"},
        headers=auth_headers(Role.OPERATOR),
    )
    assert r.status_code == 200 and r.json()["consent_status"] == "granted"

    # erase (right to be forgotten)
    r = await db_client.delete(f"/api/v1/persons/{pid}", headers=auth_headers(Role.OPERATOR))
    assert r.status_code == 204

    # tombstoned: PII gone, erased_at set, not listed
    async with raw_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT erased_at, deleted_at, external_id FROM persons WHERE id = :id"),
                {"id": pid},
            )
        ).one()
    assert row.erased_at is not None and row.deleted_at is not None
    assert row.external_id is None
    listed = (await db_client.get("/api/v1/persons?limit=500", headers=auth_headers(Role.VIEWER))).json()
    assert pid not in [p["id"] for p in listed]


# --------------------------- tamper-evident audit ---------------------------
@pytest.mark.asyncio
async def test_audit_chain_detects_tampering(db_client, auth_headers, raw_engine):
    # generate some auditable activity
    await db_client.post(
        "/api/v1/persons",
        json={"full_name": f"Audited {uuid.uuid4().hex[:8]}"},
        headers=auth_headers(Role.OPERATOR),
    )
    r = await db_client.get("/api/v1/audit/verify", headers=auth_headers(Role.ADMIN))
    assert r.json()["ok"] is True and r.json()["checked"] >= 1

    # forge a past event's metadata — the chain must break. Capture the original
    # so we can restore it and keep the test idempotent (the chain is shared state).
    async with raw_engine.begin() as conn:
        row = (
            await conn.execute(
                text("SELECT seq, metadata FROM audit_events ORDER BY seq ASC LIMIT 1")
            )
        ).one()
        seq, original = row.seq, row.metadata
        await conn.execute(
            text("UPDATE audit_events SET metadata = '{\"forged\": true}' WHERE seq = :s"),
            {"s": seq},
        )
    try:
        r = await db_client.get("/api/v1/audit/verify", headers=auth_headers(Role.ADMIN))
        body = r.json()
        assert body["ok"] is False and body["broken_seq"] == seq
    finally:
        # Restore original metadata -> the row's hash is valid again, chain intact.
        import json as _json
        async with raw_engine.begin() as conn:
            await conn.execute(
                text("UPDATE audit_events SET metadata = CAST(:m AS jsonb) WHERE seq = :s"),
                {"m": _json.dumps(original) if original is not None else None, "s": seq},
            )
    r = await db_client.get("/api/v1/audit/verify", headers=auth_headers(Role.ADMIN))
    assert r.json()["ok"] is True
