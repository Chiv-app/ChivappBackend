"""Add first_booking_promo_applied flag to booking table.

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
Create Date: 2026-12-04 17:42:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    booking_cols = {c["name"] for c in inspector.get_columns("booking")}
    if "first_booking_promo_applied" not in booking_cols:
        op.add_column(
            "booking",
            sa.Column(
                "first_booking_promo_applied",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )
    # Índices de rendimiento ya declarados en los modelos (idempotentes).
    op.create_index(
        "ix_booking_contractor_created",
        "booking",
        ["contractor_id", "created_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_booking_musician_event_date",
        "booking",
        ["musician_id", "event_date"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_booking_status",
        "booking",
        ["status"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_musician_media_musician_type_order",
        "musician_media",
        ["musician_id", "type", "order_index"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_notification_user_created",
        "notification",
        ["user_id", "created_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_notification_user_unread",
        "notification",
        ["user_id"],
        if_not_exists=True,
        postgresql_where=sa.text("is_read = false"),
    )
    op.create_index(
        "ix_payment_booking_created",
        "payment",
        ["booking_id", "created_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade no soportado en producción para la migración b4c5d6e7f8a9."
    )
