"""Agrega user.access_revoked_at: el administrador retiró el acceso y solo él lo devuelve.

Un músico con el perfil publicado y la cuenta sin habilitar solo llega a ese estado cuando un administrador
le quita el acceso, así que esas cuentas quedan marcadas.

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
Create Date: 2026-12-23 14:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "e3f4a5b6c7d8"
down_revision = "d2e3f4a5b6c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS access_revoked_at TIMESTAMPTZ')
    op.execute(
        """
        UPDATE "user" u SET access_revoked_at = now()
        WHERE u.role = 'musician' AND u.is_verified IS NOT TRUE AND u.access_revoked_at IS NULL
          AND EXISTS (
              SELECT 1 FROM musician_profile p
              WHERE p.user_id = u.id AND p.status = 'published' AND p.published_at IS NOT NULL
          )
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración e3f4a5b6c7d8."
    )
