"""Add isolated acquiring foundation, no payment routing or legacy data mutation."""
import sqlalchemy as sa
from alembic import op

revision = "068_canonical_payments"
down_revision = "067_canonical_feed"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "canonical_payment_invoices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("identity_id", sa.String(36), sa.ForeignKey("account_platform_identities.id"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("merchant", sa.String(64), nullable=False),
        sa.Column("terminal_hash", sa.String(64), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("plan_key", sa.String(64), nullable=False),
        sa.Column("price_minor", sa.BigInteger, nullable=False),
        sa.Column("credits", sa.Numeric(16, 6), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("external_id", sa.String(32)),
        sa.Column("transaction_id", sa.Integer, sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("refunded_minor", sa.BigInteger, server_default="0", nullable=False),
        sa.Column("refunded_credits", sa.Numeric(16, 6), server_default="0", nullable=False),
        sa.Column("reconcile_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "request_key", name="uq_canonical_payment_request"),
        sa.UniqueConstraint("provider", "merchant", "external_id", name="uq_canonical_payment_bank"),
        sa.UniqueConstraint("provider", "terminal_hash", "external_id", name="uq_canonical_payment_terminal"),
        sa.CheckConstraint("provider = 'tbank'", name="ck_canonical_payment_provider"),
        sa.CheckConstraint("price_minor > 0 AND credits > 0", name="ck_canonical_payment_value"),
        sa.CheckConstraint("refunded_minor >= 0 AND refunded_minor <= price_minor", name="ck_canonical_payment_refund"),
        sa.CheckConstraint("state IN ('pending','creating','unknown','awaiting','paid','refunded','failed','review')", name="ck_canonical_payment_state"),
    )
    op.create_index("uq_canonical_payment_active", "canonical_payment_invoices", ["user_id"], unique=True,
                    postgresql_where=sa.text("state IN ('pending','creating','unknown','awaiting','review')"))
    op.create_table(
        "canonical_payment_notices",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("invoice_id", sa.String(36), sa.ForeignKey("canonical_payment_invoices.id"), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("amount_minor", sa.BigInteger, nullable=False),
        sa.Column("evidence_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("invoice_id", "state", "amount_minor", name="uq_canonical_payment_notice"),
    )


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM canonical_payment_invoices) THEN
                RAISE EXCEPTION 'Retain canonical payment evidence; disable the writer instead';
            END IF;
        END $$;
    """)
    op.drop_table("canonical_payment_notices")
    op.drop_table("canonical_payment_invoices")
