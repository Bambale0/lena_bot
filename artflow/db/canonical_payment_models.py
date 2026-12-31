"""Unmounted canonical acquiring records; bank identity never shares legacy keyspace."""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from db.models import Base


class CanonicalPayment(Base):
    __tablename__ = "canonical_payment_invoices"
    __table_args__ = (
        UniqueConstraint("user_id", "request_key", name="uq_canonical_payment_request"),
        UniqueConstraint("provider", "merchant", "external_id", name="uq_canonical_payment_bank"),
        UniqueConstraint("provider", "terminal_hash", "external_id", name="uq_canonical_payment_terminal"),
        CheckConstraint("provider = 'tbank'", name="ck_canonical_payment_provider"),
        CheckConstraint("price_minor > 0 AND credits > 0", name="ck_canonical_payment_value"),
        CheckConstraint("refunded_minor >= 0 AND refunded_minor <= price_minor", name="ck_canonical_payment_refund"),
        CheckConstraint("state IN ('pending','creating','unknown','awaiting','paid','refunded','failed','review')", name="ck_canonical_payment_state"),
        Index("uq_canonical_payment_active", "user_id", unique=True,
              postgresql_where=text("state IN ('pending','creating','unknown','awaiting','review')"),
              sqlite_where=text("state IN ('pending','creating','unknown','awaiting','review')")),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    identity_id: Mapped[str] = mapped_column(String(36), ForeignKey("account_platform_identities.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    merchant: Mapped[str] = mapped_column(String(64), nullable=False)
    terminal_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_key: Mapped[str] = mapped_column(String(64), nullable=False)
    price_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    credits: Mapped[Decimal] = mapped_column(Numeric(16, 6), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(32))
    transaction_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("transactions.id"), unique=True)
    refunded_minor: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    refunded_credits: Mapped[Decimal] = mapped_column(Numeric(16, 6), default=0, server_default="0", nullable=False)
    receipt_email: Mapped[str | None] = mapped_column(String(254))
    checkout_url: Mapped[str | None] = mapped_column(String(2048))
    reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CanonicalPaymentNotice(Base):
    __tablename__ = "canonical_payment_notices"
    __table_args__ = (
        UniqueConstraint("invoice_id", "state", "amount_minor", name="uq_canonical_payment_notice"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_id: Mapped[str] = mapped_column(String(36), ForeignKey("canonical_payment_invoices.id"), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
