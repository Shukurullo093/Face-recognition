"""extend api_keys into an OAuth2 client registry (client_id, scopes, expiry...)

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-02

Adds the columns that turn opaque API keys into OAuth2 client-credentials
clients: a public ``client_id``, granted ``scopes`` (identify / enroll), an
``ip_allowlist``, per-client ``rate_limit`` / ``daily_quota``, and time-boxing
via ``expires_at`` / ``revoked_at``.

Existing keys are backfilled with a generated client_id and the default
``{identify}`` scope so they keep working as read-only 1:N callers.
"""
import secrets
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    op.add_column("api_keys", sa.Column("client_id", sa.String(64), nullable=True))
    op.add_column(
        "api_keys",
        sa.Column("scopes", postgresql.ARRAY(sa.String()), nullable=False, server_default="{}"),
    )
    op.add_column(
        "api_keys",
        sa.Column("ip_allowlist", postgresql.ARRAY(sa.String()), nullable=False, server_default="{}"),
    )
    op.add_column("api_keys", sa.Column("rate_limit", sa.String(32), nullable=True))
    op.add_column("api_keys", sa.Column("daily_quota", sa.Integer(), nullable=True))
    op.add_column("api_keys", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("api_keys", sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))

    # Backfill existing keys: generate a client_id, grant the default identify scope.
    for row in conn.execute(sa.text("SELECT id FROM api_keys")).fetchall():
        conn.execute(
            sa.text(
                "UPDATE api_keys SET client_id = :cid, scopes = ARRAY['identify'] WHERE id = :id"
            ),
            {"cid": "frc_" + secrets.token_urlsafe(16), "id": row.id},
        )

    op.alter_column("api_keys", "client_id", nullable=False)
    op.create_index("ix_api_keys_client_id", "api_keys", ["client_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_api_keys_client_id", table_name="api_keys")
    for col in (
        "client_id", "scopes", "ip_allowlist", "rate_limit",
        "daily_quota", "expires_at", "revoked_at",
    ):
        op.drop_column("api_keys", col)
