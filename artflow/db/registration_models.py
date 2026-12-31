"""Authenticated MAX-only enrollment request receipts; never exposed as credentials."""
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from db.models import Base


class AccountRegistrationChallenge(Base):
    __tablename__ = "canonical_account_registration_challenges"
    __table_args__ = (
        CheckConstraint("max_subject > 0", name="ck_registration_subject_positive"),
        CheckConstraint("state IN ('pending','confirmed','expired','cancelled')", name="ck_registration_state"),
        CheckConstraint("(state = 'confirmed') = (identity_id IS NOT NULL)", name="ck_registration_receipt_identity"),
        Index("uq_registration_active_actor", "max_subject", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
        Index("ix_registration_subject_created", "max_subject", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    max_subject: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    identity_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("account_platform_identities.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
