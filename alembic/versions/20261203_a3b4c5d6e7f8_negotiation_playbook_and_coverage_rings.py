"""Playbook de negociación escalonada y anillos concéntricos de cobertura en el mapa

Agrega a `musician_assistant_config`:
- `negotiation_rules`: JSONB con reglas de negociación escalonada y escenarios variables.
- `coverage_center_lat`, `coverage_center_lng`, `coverage_rings`: punto base y anillos de cobertura en km con recargo.

Agrega a `musician_profile`:
- `coverage_center_lat`, `coverage_center_lng`, `coverage_rings`: reutilizable en Mi Perfil, Onboarding y Asistente IA.

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-03 17:15:00.000000

"""
from typing import Sequence, Union

from alembic import op


revision: str = "a3b4c5d6e7f8"
down_revision: Union[str, Sequence[str], None] = "f2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE musician_assistant_config "
        "ADD COLUMN IF NOT EXISTS negotiation_rules JSONB NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute(
        "ALTER TABLE musician_assistant_config "
        "ADD COLUMN IF NOT EXISTS coverage_center_lat DOUBLE PRECISION"
    )
    op.execute(
        "ALTER TABLE musician_assistant_config "
        "ADD COLUMN IF NOT EXISTS coverage_center_lng DOUBLE PRECISION"
    )
    op.execute(
        "ALTER TABLE musician_assistant_config "
        "ADD COLUMN IF NOT EXISTS coverage_rings JSONB NOT NULL DEFAULT '[]'::jsonb"
    )
    op.execute(
        "ALTER TABLE musician_profile "
        "ADD COLUMN IF NOT EXISTS coverage_center_lat DOUBLE PRECISION"
    )
    op.execute(
        "ALTER TABLE musician_profile "
        "ADD COLUMN IF NOT EXISTS coverage_center_lng DOUBLE PRECISION"
    )
    op.execute(
        "ALTER TABLE musician_profile "
        "ADD COLUMN IF NOT EXISTS coverage_rings JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración a3b4c5d6e7f8 "
        "(evita pérdida destructiva de columnas de negociación y cobertura)."
    )
