"""Fechas especiales y camino de respuesta que define el músico.

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
Create Date: 2026-12-30 21:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "d9e0f1a2b3c4"
down_revision = "c8d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE musician_assistant_config ADD COLUMN IF NOT EXISTS special_dates JSONB NOT NULL DEFAULT '[]'::jsonb")
    op.execute("ALTER TABLE musician_assistant_config ADD COLUMN IF NOT EXISTS reply_path JSONB NOT NULL DEFAULT '{}'::jsonb")


def downgrade() -> None:
    raise RuntimeError("Downgrade no soportado en producción para la migración d9e0f1a2b3c4.")
