"""Private canonical media metadata; byte storage is a separate port."""
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from db.models import Base


class CanonicalMediaObject(Base):
    __tablename__ = "canonical_media_objects"
    __table_args__ = (
        UniqueConstraint("user_id", "sha256", name="uq_canonical_media_owner_digest"),
        CheckConstraint("size_bytes > 0", name="ck_canonical_media_object_size"),
        CheckConstraint("kind IN ('image','video','audio')", name="ck_canonical_media_object_kind"),
        CheckConstraint("""(kind='image' AND metadata_version=1 AND duration_ms IS NULL
AND width IS NOT NULL AND width>0 AND height IS NOT NULL AND height>0)
OR (kind='video' AND metadata_version=2 AND duration_ms IS NOT NULL AND duration_ms>0
AND width IS NOT NULL AND width>0 AND height IS NOT NULL AND height>0)
OR (kind='audio' AND metadata_version=2 AND duration_ms IS NOT NULL AND duration_ms>0
AND width IS NULL AND height IS NULL)""", name="ck_canonical_media_object_metadata"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    metadata_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CanonicalMediaUpload(Base):
    __tablename__ = "canonical_media_uploads"
    __table_args__ = (
        UniqueConstraint("identity_id", "request_key", name="uq_canonical_media_request"),
        CheckConstraint("size_bytes > 0 AND chunk_bytes BETWEEN 1 AND 2097152", name="ck_canonical_media_upload_size"),
        CheckConstraint("kind IN ('image','video','audio')", name="ck_canonical_media_upload_kind"),
        CheckConstraint("state IN ('active','complete')", name="ck_canonical_media_upload_state"),
        CheckConstraint("(state='active' AND media_id IS NULL) OR (state='complete' AND media_id IS NOT NULL)",
                        name="ck_canonical_media_receipt_state"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    identity_id: Mapped[str] = mapped_column(ForeignKey("account_platform_identities.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    media_id: Mapped[str | None] = mapped_column(ForeignKey("canonical_media_objects.id"), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CanonicalMediaChunk(Base):
    __tablename__ = "canonical_media_chunks"
    __table_args__ = (
        CheckConstraint("chunk_index BETWEEN 0 AND 255 AND size_bytes BETWEEN 1 AND 2097152", name="ck_canonical_media_chunk_size"),
    )
    upload_id: Mapped[str] = mapped_column(ForeignKey("canonical_media_uploads.id"), primary_key=True)
    chunk_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
