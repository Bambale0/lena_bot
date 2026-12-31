"""Add revision metadata to fence common feed quotes; existing rows stay revision 0."""
import sqlalchemy as sa
from alembic import op

revision = "067_canonical_feed"
down_revision = "066_canonical_generation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "canonical_feed_revisions",
        sa.Column("generation_id", sa.Integer, sa.ForeignKey("generations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.CheckConstraint("revision > 0", name="ck_canonical_feed_revision_positive"),
    )
    # Invoker rights only. Freeze the migration's controlled search_path;
    # every visibility transition, including existing legacy UPDATEs, gets
    # metadata in the same DB transaction. No backfill or media change.
    op.execute("""
        CREATE OR REPLACE FUNCTION bump_canonical_feed_revision()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path FROM CURRENT
        AS $$
        BEGIN
            INSERT INTO canonical_feed_revisions(generation_id, revision)
            VALUES (NEW.id, 1)
            ON CONFLICT (generation_id) DO UPDATE
                SET revision = canonical_feed_revisions.revision + 1;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_canonical_feed_revision ON generations")
    op.execute("""
        CREATE TRIGGER trg_canonical_feed_revision
        AFTER UPDATE OF is_public_feed ON generations
        FOR EACH ROW WHEN (OLD.is_public_feed IS DISTINCT FROM NEW.is_public_feed)
        EXECUTE FUNCTION bump_canonical_feed_revision();
    """)


def downgrade():
    # A downgrade after use would reset revisions and potentially revive old
    # quotes. Operational rollback is feature-off with the schema retained.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM canonical_feed_revisions) THEN
                RAISE EXCEPTION 'Retain feed revision history; disable the writer instead';
            END IF;
        END $$;
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_canonical_feed_revision ON generations")
    op.execute("DROP FUNCTION IF EXISTS bump_canonical_feed_revision()")
    op.drop_table("canonical_feed_revisions")
