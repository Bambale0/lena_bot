"""Append-only owner consent and withdrawal for public HappyWan repeats."""
import sqlalchemy as sa
from alembic import op

revision = "063_happywan_feed_revisions"
down_revision = "062_happywan_canary_uses"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "happywan_feed_revisions",
        sa.Column("generation_id", sa.Integer, sa.ForeignKey("generations.id"), primary_key=True),
        sa.Column("revision", sa.Integer, primary_key=True),
        sa.Column("owner_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("recipe", sa.JSON, nullable=True),
        sa.Column("grants", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    raise RuntimeError("Retain publication consent history")
