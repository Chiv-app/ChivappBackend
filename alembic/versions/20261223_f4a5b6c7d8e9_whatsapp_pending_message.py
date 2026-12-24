"""Crea whatsapp_pending_message: mensajes de WhatsApp que esperan ser atendidos juntos.

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-12-23 18:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "f4a5b6c7d8e9"
down_revision = "e3f4a5b6c7d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS whatsapp_pending_message (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
            client_phone VARCHAR(40) NOT NULL,
            client_name VARCHAR(120) NOT NULL,
            body TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_whatsapp_pending_message_chat ON whatsapp_pending_message (user_id, client_phone)"
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración f4a5b6c7d8e9."
    )
