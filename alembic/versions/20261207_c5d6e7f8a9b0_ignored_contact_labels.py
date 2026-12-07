"""Add ignored_contact_labels JSONB column to musician_whatsapp_channel.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-07 12:45:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("musician_whatsapp_channel")}
    if "ignored_contact_labels" not in cols:
        op.add_column(
            "musician_whatsapp_channel",
            sa.Column(
                "ignored_contact_labels",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
        )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración c5d6e7f8a9b0."
    )
