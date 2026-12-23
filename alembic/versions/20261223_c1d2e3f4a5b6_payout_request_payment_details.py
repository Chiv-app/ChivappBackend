"""Guarda en payout_request la operación, el destino y el motivo de rechazo.

Revision ID: c1d2e3f4a5b6
Revises: a9b0c1d2e3f4
Create Date: 2026-12-23 14:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "c1d2e3f4a5b6"
down_revision = "a9b0c1d2e3f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE payout_request ADD COLUMN IF NOT EXISTS payout_reference VARCHAR(100)")
    op.execute("ALTER TABLE payout_request ADD COLUMN IF NOT EXISTS payout_evidence_url VARCHAR(500)")
    op.execute("ALTER TABLE payout_request ADD COLUMN IF NOT EXISTS destination VARCHAR(300)")
    op.execute("ALTER TABLE payout_request ADD COLUMN IF NOT EXISTS rejection_reason TEXT")


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración c1d2e3f4a5b6."
    )
