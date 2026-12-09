"""Add private curated HappyWan trend revisions and explicit asset grants."""
import sqlalchemy as sa
from alembic import op

revision = "061_happywan_trend_grants"
down_revision = "060_happywan_intents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "happywan_trend_publications",
        sa.Column("trend_id", sa.Integer, sa.ForeignKey("user_prompts.id"), primary_key=True),
        sa.Column("revision", sa.Integer, primary_key=True),
        sa.Column("recipe", sa.JSON, nullable=False),
        sa.Column("published_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision >= 1", name="ck_happywan_trend_publication_revision"),
    )
    op.create_table(
        "happywan_trend_assets",
        sa.Column("trend_id", sa.Integer, sa.ForeignKey("user_prompts.id"), primary_key=True),
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("kind", sa.String(5), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.Integer, nullable=False),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("rights_confirmed", sa.Boolean, nullable=False),
        sa.Column("granted_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by_user_id", sa.Integer, sa.ForeignKey("users.id")),
        sa.CheckConstraint("kind IN ('image','video','audio')", name="ck_happywan_trend_asset_kind"),
        sa.CheckConstraint("byte_size > 0", name="ck_happywan_trend_asset_size"),
        sa.CheckConstraint("rights_confirmed", name="ck_happywan_trend_asset_rights"),
    )


def downgrade() -> None:
    raise RuntimeError("Retain HappyWan trend publication and rights evidence")
