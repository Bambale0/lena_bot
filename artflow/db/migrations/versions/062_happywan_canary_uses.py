"""Durable one-use slot for an explicitly eligible HappyWan synthetic canary."""
import sqlalchemy as sa
from alembic import op

revision = "062_happywan_canary_uses"
down_revision = "061_happywan_trend_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "happywan_canary_uses",
        sa.Column("trial_id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("trend_id", sa.Integer, sa.ForeignKey("user_prompts.id"), nullable=False),
        sa.Column("generation_id", sa.Integer, sa.ForeignKey("generations.id"), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    raise RuntimeError("Retain synthetic canary billing evidence")
