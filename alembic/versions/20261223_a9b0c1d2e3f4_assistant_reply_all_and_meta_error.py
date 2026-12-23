"""Asistente de WhatsApp: responde a todos menos a los bloqueados y guarda el último error de Meta.

- Apaga una sola vez el filtro de integrantes y el de chats personales, y reactiva los chats que quedaron callados.
- Agrega musician_whatsapp_channel.last_error_* (último envío rechazado por Meta y si ya se avisó al músico).
- Agrega assistant_pending_question.conversation_ids (todos los chats que hicieron la misma pregunta).

Revision ID: a9b0c1d2e3f4
Revises: f8a9b0c1d2e3
Create Date: 2026-12-23 12:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "a9b0c1d2e3f4"
down_revision = "f8a9b0c1d2e3"
branch_labels = None
depends_on = None


STATEMENTS = [
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'musician_whatsapp_channel' AND column_name = 'last_error_kind'
        ) THEN
            UPDATE musician_whatsapp_channel SET ignore_ensemble_members = FALSE, ignore_personal_chats = FALSE;
            UPDATE assistant_conversation
            SET status = 'bot_active', escalation_reason = NULL, paused_until = NULL
            WHERE status = 'ignored_personal';
        END IF;
    END $$
    """,
    "ALTER TABLE musician_whatsapp_channel ALTER COLUMN ignore_ensemble_members SET DEFAULT FALSE",
    "ALTER TABLE musician_whatsapp_channel ALTER COLUMN ignore_personal_chats SET DEFAULT FALSE",
    "ALTER TABLE musician_whatsapp_channel ADD COLUMN IF NOT EXISTS last_error_kind VARCHAR(16)",
    "ALTER TABLE musician_whatsapp_channel ADD COLUMN IF NOT EXISTS last_error_code VARCHAR(32)",
    "ALTER TABLE musician_whatsapp_channel ADD COLUMN IF NOT EXISTS last_error_message VARCHAR(300)",
    "ALTER TABLE musician_whatsapp_channel ADD COLUMN IF NOT EXISTS last_error_at TIMESTAMPTZ",
    "ALTER TABLE musician_whatsapp_channel ADD COLUMN IF NOT EXISTS last_error_notified_at TIMESTAMPTZ",
    "ALTER TABLE assistant_pending_question ADD COLUMN IF NOT EXISTS conversation_ids JSONB NOT NULL DEFAULT '[]'::jsonb",
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración a9b0c1d2e3f4."
    )
