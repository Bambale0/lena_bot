"""Additive owner-bound, one-shot video reference preparation records."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from db.models import Base


class VideoRefPreparation(Base):
    __tablename__ = "canonical_generation_video_ref_preparations"
    __table_args__ = (
        UniqueConstraint("identity_id", "request_key", name="uq_canonical_video_ref_key"),
        CheckConstraint(
            "state IN ('pending','preparing','held','prepared','failed','expired','cancelled')",
            name="ck_canonical_video_ref_state",
        ),
        CheckConstraint(
            "model IN ('happywan','bytedance/seedance-2-5')", name="ck_canonical_video_ref_model"
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    identity_id: Mapped[str] = mapped_column(
        ForeignKey("account_platform_identities.id"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    media_id: Mapped[str] = mapped_column(ForeignKey("canonical_media_objects.id"), nullable=False)
    descriptor: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    proof: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    used_quote_id: Mapped[str | None] = mapped_column(
        ForeignKey("canonical_generation_quotes.id"), nullable=True, unique=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
