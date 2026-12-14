"""Database-backed winter theme; disabled until an authorized administrator enables it."""
import sqlalchemy as sa
from alembic import op

revision = "064_winter_theme"
down_revision = "063_happywan_feed_revisions"
branch_labels = None
depends_on = None


def upgrade():
    table = op.create_table(
        "winter_theme_policy",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_by_admin_tg_id", sa.BigInteger, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_winter_theme_singleton"),
        sa.CheckConstraint("revision >= 0", name="ck_winter_theme_revision"),
    )
    op.bulk_insert(table, [{"id": 1, "enabled": False, "revision": 0}])
    op.create_table(
        "winter_theme_audit",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("previous_enabled", sa.Boolean, nullable=False),
        sa.Column("new_enabled", sa.Boolean, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False, unique=True),
        sa.Column("changed_by_admin_tg_id", sa.BigInteger, nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    raise RuntimeError("Retain administrative theme change history; disable the policy instead")
