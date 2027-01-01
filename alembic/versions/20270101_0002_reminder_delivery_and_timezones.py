"""Add durable reminder delivery state and IANA timezone metadata.

Revision ID: 20270101_0002
Revises: 20261231_0001
"""

import sqlalchemy as sa

from alembic import op

revision = "20270101_0002"
down_revision = "20261231_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("timezone_name", sa.String(length=64), nullable=True))
    op.add_column("reminders", sa.Column("timezone_name", sa.String(length=64), nullable=True))
    op.add_column(
        "reminders",
        sa.Column(
            "delivery_status",
            sa.String(length=24),
            server_default="scheduled",
            nullable=False,
        ),
    )
    op.add_column(
        "reminders",
        sa.Column(
            "delivery_attempt_count",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "reminders", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "reminders",
        sa.Column("delivery_claim_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "reminders", sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "reminders", sa.Column("last_delivery_error_category", sa.String(length=48), nullable=True)
    )
    op.create_index(
        "ix_reminders_delivery_due",
        "reminders",
        ["delivery_status", "remind_at", "next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_reminders_delivery_due", table_name="reminders")
    op.drop_column("reminders", "last_delivery_error_category")
    op.drop_column("reminders", "delivered_at")
    op.drop_column("reminders", "delivery_claim_expires_at")
    op.drop_column("reminders", "next_attempt_at")
    op.drop_column("reminders", "delivery_attempt_count")
    op.drop_column("reminders", "delivery_status")
    op.drop_column("reminders", "timezone_name")
    op.drop_column("users", "timezone_name")
