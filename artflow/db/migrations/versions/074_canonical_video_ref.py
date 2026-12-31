"""One-image video reference preparation evidence."""

import sqlalchemy as sa
from alembic import op

revision = "074_canonical_video_ref"
down_revision = "073_canonical_private_av"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "canonical_generation_video_ref_preparations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "identity_id",
            sa.String(36),
            sa.ForeignKey("account_platform_identities.id"),
            nullable=False,
        ),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column(
            "media_id", sa.String(36), sa.ForeignKey("canonical_media_objects.id"), nullable=False
        ),
        sa.Column("descriptor", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("proof", sa.JSON()),
        sa.Column(
            "used_quote_id",
            sa.String(36),
            sa.ForeignKey("canonical_generation_quotes.id"),
            unique=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("identity_id", "request_key", name="uq_canonical_video_ref_key"),
        sa.CheckConstraint(
            "state IN ('pending','preparing','held','prepared','failed','expired','cancelled')",
            name="ck_canonical_video_ref_state",
        ),
        sa.CheckConstraint(
            "model IN ('happywan','bytedance/seedance-2-5')", name="ck_canonical_video_ref_model"
        ),
    )


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM canonical_generation_video_ref_preparations)
        THEN RAISE EXCEPTION 'Retain canonical preparation evidence; disable routes instead'; END IF; END $$;""")
    op.drop_table("canonical_generation_video_ref_preparations")
