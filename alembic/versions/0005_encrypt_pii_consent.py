"""encrypt PII + biometric thumbnails at rest; add consent / retention lifecycle

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-02

What this does
--------------
Moves person PII (``external_id``, ``full_name``, ``metadata``) and the face
``thumbnail`` + ``image_path`` from plaintext to application-encrypted ``BYTEA``
(AES-256-GCM, see ``app.core.crypto``). The 512-D ``embedding`` stays plaintext
so pgvector HNSW search keeps working — it is protected at the DB/disk layer and
by access control instead.

Because ciphertext is not searchable, two deterministic HMAC *blind index*
columns are added (``external_id_bidx`` unique, ``full_name_bidx``) so lookups
and uniqueness still work.

Also adds consent + data-lifecycle columns (consent_status/at/reference,
retention_until, deleted_at, erased_at) for right-to-erasure and storage
limitation.

Data migration: existing rows are read in plaintext and re-written encrypted in
Python using the live app keyring. **The encryption keys in use when this runs
become required forever to read the data** — back them up.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.crypto import blind_index, encrypt

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    # ---------------- persons: PII -> encrypted + blind indexes ----------------
    op.add_column("persons", sa.Column("external_id_enc", sa.LargeBinary(), nullable=True))
    op.add_column("persons", sa.Column("full_name_enc", sa.LargeBinary(), nullable=True))
    op.add_column("persons", sa.Column("metadata_enc", sa.LargeBinary(), nullable=True))
    op.add_column("persons", sa.Column("external_id_bidx", sa.String(64), nullable=True))
    op.add_column("persons", sa.Column("full_name_bidx", sa.String(64), nullable=True))

    consent_enum = sa.Enum(
        "unknown", "granted", "withheld", "withdrawn", name="consent_status"
    )
    consent_enum.create(conn, checkfirst=True)
    op.add_column(
        "persons",
        sa.Column(
            "consent_status",
            consent_enum,
            nullable=False,
            server_default="unknown",
        ),
    )
    op.add_column("persons", sa.Column("consent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("persons", sa.Column("consent_reference", sa.String(255), nullable=True))
    op.add_column("persons", sa.Column("retention_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("persons", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("persons", sa.Column("erased_at", sa.DateTime(timezone=True), nullable=True))

    rows = conn.execute(
        sa.text("SELECT id, external_id, full_name, metadata::text AS meta FROM persons")
    ).fetchall()
    for row in rows:
        ext = row.external_id
        conn.execute(
            sa.text(
                "UPDATE persons SET "
                "external_id_enc = :ee, external_id_bidx = :eb, "
                "full_name_enc = :fe, full_name_bidx = :fb, "
                "metadata_enc = :me WHERE id = :id"
            ),
            {
                "ee": encrypt(ext.encode("utf-8")) if ext is not None else None,
                "eb": blind_index(ext) if ext else None,
                "fe": encrypt(row.full_name.encode("utf-8")),
                "fb": blind_index(row.full_name),
                "me": encrypt(row.meta.encode("utf-8")) if row.meta is not None else None,
                "id": row.id,
            },
        )

    # Swap columns: drop plaintext (drops the old unique(external_id) too), rename enc in.
    op.drop_column("persons", "external_id")
    op.drop_column("persons", "full_name")
    op.drop_column("persons", "metadata")
    op.alter_column("persons", "external_id_enc", new_column_name="external_id")
    op.alter_column("persons", "full_name_enc", new_column_name="full_name")
    op.alter_column("persons", "metadata_enc", new_column_name="metadata")

    op.alter_column("persons", "full_name", nullable=False)
    op.alter_column("persons", "full_name_bidx", nullable=False)
    op.create_index("ix_persons_full_name_bidx", "persons", ["full_name_bidx"])
    op.create_index(
        "ix_persons_external_id_bidx", "persons", ["external_id_bidx"], unique=True
    )

    # ---------------- faces: thumbnail + image_path -> encrypted ----------------
    op.add_column("faces", sa.Column("thumbnail_enc", sa.LargeBinary(), nullable=True))
    op.add_column("faces", sa.Column("image_path_enc", sa.LargeBinary(), nullable=True))

    face_rows = conn.execute(
        sa.text("SELECT id, thumbnail, image_path FROM faces")
    ).fetchall()
    for row in face_rows:
        thumb = row.thumbnail
        path = row.image_path
        conn.execute(
            sa.text(
                "UPDATE faces SET thumbnail_enc = :te, image_path_enc = :pe WHERE id = :id"
            ),
            {
                "te": encrypt(bytes(thumb)) if thumb is not None else None,
                "pe": encrypt(path.encode("utf-8")) if path is not None else None,
                "id": row.id,
            },
        )

    op.drop_column("faces", "thumbnail")
    op.drop_column("faces", "image_path")
    op.alter_column("faces", "thumbnail_enc", new_column_name="thumbnail")
    op.alter_column("faces", "image_path_enc", new_column_name="image_path")


def downgrade() -> None:
    conn = op.get_bind()
    from app.core.crypto import decrypt

    # ---- faces: decrypt back to plaintext ----
    op.add_column("faces", sa.Column("thumbnail_dec", sa.LargeBinary(), nullable=True))
    op.add_column("faces", sa.Column("image_path_dec", sa.String(1024), nullable=True))
    for row in conn.execute(sa.text("SELECT id, thumbnail, image_path FROM faces")).fetchall():
        conn.execute(
            sa.text("UPDATE faces SET thumbnail_dec = :t, image_path_dec = :p WHERE id = :id"),
            {
                "t": decrypt(bytes(row.thumbnail)) if row.thumbnail is not None else None,
                "p": decrypt(bytes(row.image_path)).decode("utf-8")
                if row.image_path is not None
                else None,
                "id": row.id,
            },
        )
    op.drop_column("faces", "thumbnail")
    op.drop_column("faces", "image_path")
    op.alter_column("faces", "thumbnail_dec", new_column_name="thumbnail")
    op.alter_column("faces", "image_path_dec", new_column_name="image_path")

    # ---- persons: decrypt back to plaintext ----
    op.add_column("persons", sa.Column("external_id_dec", sa.String(128), nullable=True))
    op.add_column("persons", sa.Column("full_name_dec", sa.String(255), nullable=True))
    op.add_column("persons", sa.Column("metadata_dec", sa.dialects.postgresql.JSONB(), nullable=True))
    for row in conn.execute(
        sa.text("SELECT id, external_id, full_name, metadata FROM persons")
    ).fetchall():
        conn.execute(
            sa.text(
                "UPDATE persons SET external_id_dec = :e, full_name_dec = :f, "
                "metadata_dec = CAST(:m AS jsonb) WHERE id = :id"
            ),
            {
                "e": decrypt(bytes(row.external_id)).decode("utf-8")
                if row.external_id is not None
                else None,
                "f": decrypt(bytes(row.full_name)).decode("utf-8"),
                "m": decrypt(bytes(row.metadata)).decode("utf-8")
                if row.metadata is not None
                else "{}",
                "id": row.id,
            },
        )
    op.drop_index("ix_persons_external_id_bidx", table_name="persons")
    op.drop_index("ix_persons_full_name_bidx", table_name="persons")
    op.drop_column("persons", "external_id")
    op.drop_column("persons", "full_name")
    op.drop_column("persons", "metadata")
    op.alter_column("persons", "external_id_dec", new_column_name="external_id")
    op.alter_column("persons", "full_name_dec", new_column_name="full_name")
    op.alter_column("persons", "metadata_dec", new_column_name="metadata")
    op.alter_column("persons", "full_name", nullable=False)
    op.alter_column("persons", "metadata", nullable=False, server_default="{}")
    op.create_unique_constraint("persons_external_id_key", "persons", ["external_id"])
    op.create_index("ix_persons_external_id", "persons", ["external_id"], unique=True)

    for col in (
        "external_id_bidx", "full_name_bidx", "consent_status", "consent_at",
        "consent_reference", "retention_until", "deleted_at", "erased_at",
    ):
        op.drop_column("persons", col)
    sa.Enum(name="consent_status").drop(conn, checkfirst=True)
