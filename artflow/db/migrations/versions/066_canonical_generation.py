"""Inactive, additive canonical generation admission/quote/outbox foundation."""

import sqlalchemy as sa
from alembic import op

revision = "066_canonical_generation"
down_revision = "065_platform_identity"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "canonical_generation_quotes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "identity_id",
            sa.String(36),
            sa.ForeignKey("account_platform_identities.id"),
            nullable=False,
        ),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("credits", sa.Numeric(16, 3), nullable=False),
        sa.Column("cost_id", sa.Integer, sa.ForeignKey("model_costs.id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("credits > 0", name="ck_canonical_quote_cost"),
    )
    op.create_table(
        "canonical_generation_admissions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "quote_id",
            sa.String(36),
            sa.ForeignKey("canonical_generation_quotes.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column(
            "generation_id",
            sa.Integer,
            sa.ForeignKey("generations.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("credits", sa.Numeric(16, 3), nullable=False),
        sa.Column("provider_request_id", sa.String(36), nullable=False, unique=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("user_id", "request_key", name="uq_canonical_admission_user_key"),
        sa.CheckConstraint("credits > 0", name="ck_canonical_admission_cost"),
    )
    op.create_table(
        "canonical_generation_outbox",
        sa.Column(
            "admission_id",
            sa.String(36),
            sa.ForeignKey("canonical_generation_admissions.id"),
            primary_key=True,
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("provider_snapshot", sa.JSON, nullable=True),
        sa.Column("next_reconcile_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "state IN ('held','submitting','unknown','accepted','done','failed')",
            name="ck_canonical_outbox_state",
        ),
    )


def downgrade():
    if (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS (SELECT 1 FROM canonical_generation_admissions)"))
        .scalar()
    ):
        raise RuntimeError("Cannot drop canonical generation admission evidence")
    op.drop_table("canonical_generation_outbox")
    op.drop_table("canonical_generation_admissions")
    op.drop_table("canonical_generation_quotes")
