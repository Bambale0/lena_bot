"""Add read-only MAX bridge identity and replay protection tables."""
import sqlalchemy as sa
from alembic import op

revision = "065_platform_identity"
down_revision = "064_winter_theme"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_platform_identities",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("subject", sa.BigInteger, nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("platform", "subject", name="uq_platform_identity_subject"),
        sa.UniqueConstraint("user_id", "platform", name="uq_platform_identity_user"),
        sa.CheckConstraint("platform = 'max'", name="ck_platform_identity_max"),
    )
    op.create_table(
        "identity_link_challenges",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("max_subject", sa.BigInteger, nullable=False),
        sa.Column("tg_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("state IN ('pending_tg','pending_max','linked','expired','cancelled')", name="ck_identity_link_state"),
    )
    op.create_index("ix_identity_link_actor_expiry", "identity_link_challenges", ["max_subject", "expires_at"])
    op.create_index("uq_identity_link_active_actor", "identity_link_challenges", ["max_subject"], unique=True,
                    postgresql_where=sa.text("state IN ('pending_tg','pending_max')"),
                    sqlite_where=sa.text("state IN ('pending_tg','pending_max')"))
    op.create_table("internal_request_nonces",
                    sa.Column("key_id", sa.String(64), primary_key=True),
                    sa.Column("nonce", sa.String(32), primary_key=True),
                    sa.Column("actor", sa.BigInteger, nullable=False),
                    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_internal_request_nonces_expires_at", "internal_request_nonces", ["expires_at"])
    op.create_table("internal_rate_buckets",
                    sa.Column("key_id", sa.String(64), primary_key=True),
                    sa.Column("actor", sa.BigInteger, primary_key=True),
                    sa.Column("window", sa.BigInteger, primary_key=True),
                    sa.Column("count", sa.Integer, nullable=False))
    op.create_index("ix_internal_rate_buckets_window", "internal_rate_buckets", ["window"])


def downgrade():
    raise RuntimeError("Disable the feature; preserve identity link history.")
