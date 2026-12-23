"""Reprogramar una reserva pagada: fecha propuesta, fecha original e historial de cambios.

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
Create Date: 2026-12-23 18:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "d2e3f4a5b6c7"
down_revision = "c1d2e3f4a5b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS pending_event_date DATE")
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS pending_start_time TIME")
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS pending_end_time TIME")
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS original_event_date DATE")
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS original_start_time TIME")
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS original_end_time TIME")
    op.execute("ALTER TABLE booking ADD COLUMN IF NOT EXISTS date_changes JSONB")


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración d2e3f4a5b6c7."
    )
