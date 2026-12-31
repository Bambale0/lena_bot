"""Add versioned private AV metadata; preserve original image rows."""

import sqlalchemy as sa
from alembic import op

revision = "073_canonical_private_av"
down_revision = "072_max_only_registration"
branch_labels = None
depends_on = None

OBJECTS = "canonical_media_objects"
UPLOADS = "canonical_media_uploads"
KINDS = "kind IN ('image','video','audio')"
METADATA = """(kind='image' AND metadata_version=1 AND duration_ms IS NULL
AND width IS NOT NULL AND width>0 AND height IS NOT NULL AND height>0)
OR (kind='video' AND metadata_version=2 AND duration_ms IS NOT NULL AND duration_ms>0
AND width IS NOT NULL AND width>0 AND height IS NOT NULL AND height>0)
OR (kind='audio' AND metadata_version=2 AND duration_ms IS NOT NULL AND duration_ms>0
AND width IS NULL AND height IS NULL)"""


def upgrade():
    op.add_column(OBJECTS, sa.Column("duration_ms", sa.BigInteger(), nullable=True))
    op.add_column(
        OBJECTS, sa.Column("metadata_version", sa.Integer(), server_default="1", nullable=False)
    )
    op.drop_constraint("ck_canonical_media_object_kind", OBJECTS, type_="check")
    op.drop_constraint("ck_canonical_media_object_dimensions", OBJECTS, type_="check")
    op.alter_column(OBJECTS, "width", existing_type=sa.Integer(), nullable=True)
    op.alter_column(OBJECTS, "height", existing_type=sa.Integer(), nullable=True)
    op.create_check_constraint("ck_canonical_media_object_kind", OBJECTS, KINDS)
    op.create_check_constraint("ck_canonical_media_object_metadata", OBJECTS, METADATA)
    op.drop_constraint("ck_canonical_media_upload_kind", UPLOADS, type_="check")
    op.create_check_constraint("ck_canonical_media_upload_kind", UPLOADS, KINDS)


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM canonical_media_objects WHERE kind <> 'image')
           OR EXISTS (SELECT 1 FROM canonical_media_uploads WHERE kind <> 'image') THEN
            RAISE EXCEPTION 'Retain canonical AV evidence; disable routes instead';
        END IF;
    END $$;""")
    op.drop_constraint("ck_canonical_media_upload_kind", UPLOADS, type_="check")
    op.create_check_constraint("ck_canonical_media_upload_kind", UPLOADS, "kind='image'")
    op.drop_constraint("ck_canonical_media_object_metadata", OBJECTS, type_="check")
    op.drop_constraint("ck_canonical_media_object_kind", OBJECTS, type_="check")
    op.alter_column(OBJECTS, "width", existing_type=sa.Integer(), nullable=False)
    op.alter_column(OBJECTS, "height", existing_type=sa.Integer(), nullable=False)
    op.create_check_constraint("ck_canonical_media_object_kind", OBJECTS, "kind='image'")
    op.create_check_constraint(
        "ck_canonical_media_object_dimensions", OBJECTS, "width>0 AND height>0"
    )
    op.drop_column(OBJECTS, "metadata_version")
    op.drop_column(OBJECTS, "duration_ms")
