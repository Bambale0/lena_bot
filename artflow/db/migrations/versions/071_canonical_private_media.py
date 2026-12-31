"""Add private canonical photo media upload receipts."""
import sqlalchemy as sa
from alembic import op

revision = "071_canonical_private_media"
down_revision = "070_canonical_video_precision"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "canonical_media_objects",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("mime", sa.String(128), nullable=False),
        sa.Column("width", sa.Integer, nullable=False),
        sa.Column("height", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "sha256", name="uq_canonical_media_owner_digest"),
        sa.CheckConstraint("size_bytes > 0", name="ck_canonical_media_object_size"),
        sa.CheckConstraint("kind = 'image'", name="ck_canonical_media_object_kind"),
        sa.CheckConstraint("width > 0 AND height > 0", name="ck_canonical_media_object_dimensions"),
    )
    op.create_table(
        "canonical_media_uploads",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("identity_id", sa.String(36), sa.ForeignKey("account_platform_identities.id"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("mime", sa.String(128), nullable=False),
        sa.Column("chunk_bytes", sa.Integer, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("media_id", sa.String(36), sa.ForeignKey("canonical_media_objects.id"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("identity_id", "request_key", name="uq_canonical_media_request"),
        sa.CheckConstraint("size_bytes > 0 AND chunk_bytes BETWEEN 1 AND 2097152", name="ck_canonical_media_upload_size"),
        sa.CheckConstraint("kind = 'image'", name="ck_canonical_media_upload_kind"),
        sa.CheckConstraint("state IN ('active','complete')", name="ck_canonical_media_upload_state"),
        sa.CheckConstraint("(state='active' AND media_id IS NULL) OR (state='complete' AND media_id IS NOT NULL)",
                           name="ck_canonical_media_receipt_state"),
    )
    op.create_index("ix_canonical_media_uploads_expires_at", "canonical_media_uploads", ["expires_at"])
    op.create_table(
        "canonical_media_chunks",
        sa.Column("upload_id", sa.String(36), sa.ForeignKey("canonical_media_uploads.id"), primary_key=True),
        sa.Column("chunk_index", sa.Integer, primary_key=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer, nullable=False),
        sa.CheckConstraint("chunk_index BETWEEN 0 AND 255 AND size_bytes BETWEEN 1 AND 2097152", name="ck_canonical_media_chunk_size"),
    )


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM canonical_media_objects)
               OR EXISTS (SELECT 1 FROM canonical_media_uploads) THEN
                RAISE EXCEPTION 'Retain canonical media evidence; disable routes instead';
            END IF;
        END $$;
    """)
    op.drop_table("canonical_media_chunks")
    op.drop_table("canonical_media_uploads")
    op.drop_table("canonical_media_objects")
