"""Add two empty observation tables, with no backfill or history mutation."""
import sqlalchemy as sa
from alembic import op

revision = "063_retention_observations"
down_revision = "062_happywan_canary_uses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "retention_publication_observations",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("generation_id", sa.Integer, nullable=False),
        sa.Column("owner_id", sa.Integer, nullable=False),
        sa.Column("event", sa.String(12), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("event IN ('published', 'withdrawn')", name="ck_retention_obs_publication_event"),
    )
    op.create_index(
        "ix_retention_obs_publication_generation_event", "retention_publication_observations",
        ["generation_id", "owner_id", "id"],
    )
    op.create_table(
        "retention_owned_upload_receipts",
        sa.Column("path_key", sa.String(160), primary_key=True),
        sa.Column("owner_id", sa.Integer, nullable=False),
        sa.Column("producer", sa.String(24), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.BigInteger, nullable=False),
        sa.Column("device", sa.BigInteger, nullable=False),
        sa.Column("inode", sa.BigInteger, nullable=False),
        sa.Column("mtime_ns", sa.BigInteger, nullable=False),
        sa.Column("ctime_ns", sa.BigInteger, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("byte_size > 0", name="ck_retention_upload_positive_size"),
        sa.CheckConstraint("producer = 'web_owned_upload_v1'", name="ck_retention_upload_producer"),
    )
    op.create_index("ix_retention_upload_owner_time", "retention_owned_upload_receipts", ["owner_id", "recorded_at"])


def downgrade() -> None:
    raise RuntimeError("Retain forward-only media observation evidence on application rollback")
