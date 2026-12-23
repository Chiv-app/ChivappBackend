"""Agrega assistant_conversation.paused_until (pausa temporal cuando el músico escribe desde su WhatsApp).

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
Create Date: 2026-12-23 10:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "e7f8a9b0c1d2"
down_revision = "d6e7f8a9b0c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS paused_until TIMESTAMPTZ"
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración e7f8a9b0c1d2."
    )
