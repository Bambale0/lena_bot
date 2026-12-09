"""Create owner-scoped HappyWan launch intents without enabling the model."""
import sqlalchemy as sa
from alembic import op

revision = "060_happywan_intents"
down_revision = "059_trend_single_unlinked_actor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "happywan_intents",
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("intent_id", sa.String(36), primary_key=True),
        sa.Column("generation_id", sa.Integer, sa.ForeignKey("generations.id"), nullable=False, unique=True),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    # Preserve paid identity evidence; feature rollback is a model gate, not a table drop.
    raise RuntimeError("HappyWan intent history must be retained")
