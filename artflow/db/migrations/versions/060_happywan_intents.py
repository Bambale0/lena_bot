"""Create owner-scoped HappyWan launch intents without enabling the model."""
import sqlalchemy as sa
from alembic import op

revision = "060_happywan_intents"
down_revision = "059_trend_single_unlinked_actor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().execute(sa.text(
        "SELECT is_active FROM model_costs WHERE model_key = 'happywan'"
    )).scalar():
        raise RuntimeError("Refuse dark rollout: HappyWan already active")
    op.create_table(
        "happywan_intents",
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("intent_id", sa.String(36), primary_key=True),
        sa.Column("generation_id", sa.Integer, sa.ForeignKey("generations.id"), nullable=False, unique=True),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    # Owner-approved initial values, subsequently editable through ModelCost admin.
    # A disabled base row keeps every HappyWan entry point closed after deployment.
    op.execute(sa.text(
        "INSERT INTO model_costs (model_key, display_name, gen_type, credits, is_active) VALUES "
        "('happywan', 'HappyWan', 'video', 4, FALSE), "
        "('happywan__resolution=480p', 'HappyWan 480p', 'video', 2, TRUE), "
        "('happywan__resolution=720p', 'HappyWan 720p', 'video', 4, TRUE), "
        "('happywan__resolution=1080p', 'HappyWan 1080p', 'video', 6, TRUE) "
        "ON CONFLICT (model_key) DO NOTHING"
    ))


def downgrade() -> None:
    # Preserve paid identity evidence; feature rollback is a model gate, not a table drop.
    raise RuntimeError("HappyWan intent history must be retained")
