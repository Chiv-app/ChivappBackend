"""Bandeja del asistente: chats leídos, archivados y eliminados.

Revision ID: b7c8d9e0f1a2
Revises: f4a5b6c7d8e9
Create Date: 2026-12-30 10:00:00.000000
"""

from __future__ import annotations

from alembic import op


revision = "b7c8d9e0f1a2"
down_revision = "f4a5b6c7d8e9"
branch_labels = None
depends_on = None


STATEMENTS = [
    # Lo que ya existía no debe aparecer de golpe como «sin leer»: `last_client_message_at` empieza vacío.
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS last_client_message_at TIMESTAMPTZ",
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS last_read_at TIMESTAMPTZ",
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ",
    "ALTER TABLE assistant_conversation ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS ix_assistant_conversation_inbox ON assistant_conversation (user_id, last_message_at)",
    "CREATE INDEX IF NOT EXISTS ix_assistant_conversation_updated ON assistant_conversation (user_id, updated_at)",
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("Downgrade no soportado en producción para la migración b7c8d9e0f1a2.")
