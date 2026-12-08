"""Add explicit payment_mode column to booking table.

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-12-08 12:30:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "d6e7f8a9b0c1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    booking_cols = {c["name"] for c in inspector.get_columns("booking")}
    if "payment_mode" not in booking_cols:
        op.add_column(
            "booking",
            sa.Column(
                "payment_mode",
                sa.String(),
                nullable=False,
                server_default=sa.text("'platform'"),
            ),
        )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración d6e7f8a9b0c1."
    )
