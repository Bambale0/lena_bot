"""Widen canonical wallet amount scale without changing legacy balances."""
import sqlalchemy as sa
from alembic import op

revision = "070_canonical_video_precision"
down_revision = "069_canonical_checkout"
branch_labels = None
depends_on = None

_TABLES = ("canonical_generation_quotes", "canonical_generation_admissions")

def upgrade():
    for table in _TABLES:
        op.alter_column(table, "credits", existing_type=sa.Numeric(16, 3), type_=sa.Numeric(19, 6), existing_nullable=False)

def downgrade():
    bind = op.get_bind()
    for table in _TABLES:
        if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE credits != round(credits, 3))")):
            raise RuntimeError("Cannot truncate canonical fractional billing evidence")
    for table in _TABLES:
        op.alter_column(table, "credits", existing_type=sa.Numeric(19, 6), type_=sa.Numeric(16, 3), existing_nullable=False)
