"""Transient receipt email and approved checkout URL, no activation."""
import sqlalchemy as sa
from alembic import op

revision = "069_canonical_checkout"
down_revision = "068_canonical_payments"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("canonical_payment_invoices", sa.Column("receipt_email", sa.String(254)))
    op.add_column("canonical_payment_invoices", sa.Column("checkout_url", sa.String(2048)))


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM canonical_payment_invoices
                       WHERE receipt_email IS NOT NULL OR checkout_url IS NOT NULL) THEN
                RAISE EXCEPTION 'Retain active checkout evidence; disable routes instead';
            END IF;
        END $$;
    """)
    op.drop_column("canonical_payment_invoices", "checkout_url")
    op.drop_column("canonical_payment_invoices", "receipt_email")
