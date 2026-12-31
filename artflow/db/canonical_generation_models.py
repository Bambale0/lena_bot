"""Additive canonical MAX→APIX admission records; no routing or workers."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from db.models import Base


class CanonicalQuote(Base):
    __tablename__ = "canonical_generation_quotes"
    __table_args__ = (CheckConstraint("credits > 0", name="ck_canonical_quote_cost"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    identity_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("account_platform_identities.id"), nullable=False
    )
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    credits: Mapped[Decimal] = mapped_column(Numeric(19, 6), nullable=False)
    cost_id: Mapped[int] = mapped_column(Integer, ForeignKey("model_costs.id"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CanonicalAdmission(Base):
    __tablename__ = "canonical_generation_admissions"
    __table_args__ = (
        UniqueConstraint("user_id", "request_key", name="uq_canonical_admission_user_key"),
        CheckConstraint("credits > 0", name="ck_canonical_admission_cost"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    quote_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("canonical_generation_quotes.id"), nullable=False, unique=True
    )
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    generation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("generations.id"), nullable=False, unique=True
    )
    credits: Mapped[Decimal] = mapped_column(Numeric(19, 6), nullable=False)
    provider_request_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CanonicalSubmissionOutbox(Base):
    __tablename__ = "canonical_generation_outbox"
    __table_args__ = (
        CheckConstraint(
            "state IN ('held','submitting','unknown','accepted','done','failed')",
            name="ck_canonical_outbox_state",
        ),
    )
    admission_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("canonical_generation_admissions.id"), primary_key=True
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    next_reconcile_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
