"""Cupo separado de simulador, límite anti-spam por contacto y overrides por músico

Agrega a `assistant_platform_settings`:
- `monthly_sim_calls_per_musician`: cupo mensual de pruebas en el Simulador por músico (default 60).
- `max_messages_per_contact_per_hour`: límite anti-spam por teléfono entrante y hora (default 20).

Agrega a `musician_whatsapp_channel`:
- `ai_calls_limit_override`, `audio_limit_override`, `sim_calls_limit_override`: topes individuales por músico.
- `admin_paused`, `admin_pause_reason`: pausa de emergencia por músico controlada por Admin.
- Cambia default de `ignore_ensemble_members` a `true` para canales nuevos.

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-03 16:25:00.000000

"""
from typing import Sequence, Union

from alembic import op


revision: str = "f2a3b4c5d6e7"
down_revision: Union[str, Sequence[str], None] = "e1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE assistant_platform_settings "
        "ADD COLUMN IF NOT EXISTS monthly_sim_calls_per_musician INTEGER NOT NULL DEFAULT 60"
    )
    op.execute(
        "ALTER TABLE assistant_platform_settings "
        "ADD COLUMN IF NOT EXISTS max_messages_per_contact_per_hour INTEGER NOT NULL DEFAULT 20"
    )
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ALTER COLUMN ignore_ensemble_members SET DEFAULT true"
    )
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ADD COLUMN IF NOT EXISTS ai_calls_limit_override INTEGER"
    )
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ADD COLUMN IF NOT EXISTS audio_limit_override INTEGER"
    )
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ADD COLUMN IF NOT EXISTS sim_calls_limit_override INTEGER"
    )
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ADD COLUMN IF NOT EXISTS admin_paused BOOLEAN NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ADD COLUMN IF NOT EXISTS admin_pause_reason VARCHAR(255)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE musician_whatsapp_channel DROP COLUMN IF EXISTS admin_pause_reason")
    op.execute("ALTER TABLE musician_whatsapp_channel DROP COLUMN IF EXISTS admin_paused")
    op.execute("ALTER TABLE musician_whatsapp_channel DROP COLUMN IF EXISTS sim_calls_limit_override")
    op.execute("ALTER TABLE musician_whatsapp_channel DROP COLUMN IF EXISTS audio_limit_override")
    op.execute("ALTER TABLE musician_whatsapp_channel DROP COLUMN IF EXISTS ai_calls_limit_override")
    op.execute(
        "ALTER TABLE musician_whatsapp_channel "
        "ALTER COLUMN ignore_ensemble_members SET DEFAULT false"
    )
    op.execute(
        "ALTER TABLE assistant_platform_settings "
        "DROP COLUMN IF EXISTS max_messages_per_contact_per_hour"
    )
    op.execute(
        "ALTER TABLE assistant_platform_settings "
        "DROP COLUMN IF EXISTS monthly_sim_calls_per_musician"
    )
