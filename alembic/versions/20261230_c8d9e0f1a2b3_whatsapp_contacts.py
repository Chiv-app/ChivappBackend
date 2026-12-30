"""Clientes con nombre de usuario de WhatsApp: número, identificador de Meta y usuario de la misma persona.

Revision ID: c8d9e0f1a2b3
Revises: b7c8d9e0f1a2
Create Date: 2026-12-30 18:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "c8d9e0f1a2b3"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None


STATEMENTS = [
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS client_wa_user_id VARCHAR(160)",
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS client_username VARCHAR(64)",
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS musician_paused_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS ix_assistant_conversation_wa_user ON assistant_conversation (user_id, client_wa_user_id)",
    "ALTER TABLE whatsapp_pending_message ALTER COLUMN client_phone TYPE VARCHAR(160)",
    """
    CREATE TABLE IF NOT EXISTS whatsapp_contact (
        id UUID PRIMARY KEY,
        user_id UUID NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
        wa_user_id VARCHAR(160) NOT NULL,
        phone VARCHAR(40),
        username VARCHAR(64),
        created_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_whatsapp_contact_user_id ON whatsapp_contact (user_id, wa_user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_whatsapp_contact_phone ON whatsapp_contact (user_id, phone)",
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("Downgrade no soportado en producción para la migración c8d9e0f1a2b3.")
