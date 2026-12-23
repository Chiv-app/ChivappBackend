"""Separa la verificación de identidad del músico de la publicación de su perfil.

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-12-23 11:00:00.000000
"""

from __future__ import annotations

from alembic import op

from app.db.identity_migration import IDENTITY_STATEMENTS


revision = "f8a9b0c1d2e3"
down_revision = "e7f8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in IDENTITY_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración f8a9b0c1d2e3."
    )
