"""Persist Telegram webhook updates before acknowledging delivery.

Revision ID: 064_telegram_update_inbox
Revises: 063_happywan_feed_revisions
"""
import sqlalchemy as sa
from alembic import op

revision = "064_telegram_update_inbox"
down_revision = "063_happywan_feed_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_update_inbox",
        sa.Column("bot_name", sa.String(length=64), nullable=False),
        sa.Column("update_id", sa.BigInteger(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("bot_name", "update_id", name="pk_telegram_update_inbox"),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed', 'unknown')",
            name="ck_telegram_update_inbox_status",
        ),
    )
    op.create_index(
        "ix_telegram_update_inbox_status_received",
        "telegram_update_inbox",
        ["status", "received_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_telegram_update_inbox_status_received", table_name="telegram_update_inbox")
    op.drop_table("telegram_update_inbox")
