# db/models.py
from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class GenerationType(str, enum.Enum):
    image = "image"
    video = "video"
    music = "music"


class GenerationStatus(str, enum.Enum):
    pending = "pending"
    processing = "processing"
    done = "done"
    failed = "failed"


class ImageSessionStatus(str, enum.Enum):
    active = "active"
    archived = "archived"


class ImageGenerationAction(str, enum.Enum):
    initial = "initial"
    remix = "remix"
    repeat = "repeat"
    reference_update = "reference_update"
    animate = "animate"


class TransactionStatus(str, enum.Enum):
    pending = "pending"
    paid = "paid"
    failed = "failed"
    refunded = "refunded"


class PaymentProvider(str, enum.Enum):
    yookassa = "yookassa"
    cryptobot = "cryptobot"
    tbank = "tbank"
    telegram_stars = "telegram_stars"
    lava = "lava"
    tribute = "tribute"


class PromoRewardType(str, enum.Enum):
    credits = "credits"
    discount_percent = "discount_percent"
    discount_amount = "discount_amount"
    free_generation = "free_generation"


class WithdrawalStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str | None] = mapped_column(String(256))
    email: Mapped[str | None] = mapped_column(String(256), unique=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(32), unique=True, index=True)
    photo_url: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str | None] = mapped_column(String(256))
    password_set_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credits: Mapped[float] = mapped_column(Float, default=0, nullable=False)

    # Subscription (prepared, not active in v1)
    is_subscribed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    subscription_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # 3-level referral
    referrer_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    referrer_l2_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    referrer_l3_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    referral_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    referral_balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False, server_default="0")

    language: Mapped[str] = mapped_column(String(8), default="ru", nullable=False, server_default="ru")

    is_banned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_telegram_activity_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    generations: Mapped[list[Generation]] = relationship(back_populates="user", lazy="noload")
    suno_voices: Mapped[list["SunoVoice"]] = relationship(back_populates="user", lazy="noload")
    transactions: Mapped[list[Transaction]] = relationship(back_populates="user", lazy="noload")
    referral_commissions: Mapped[list["ReferralCommissionLedger"]] = relationship(
        foreign_keys="ReferralCommissionLedger.recipient_user_id",
        back_populates="recipient_user",
        lazy="noload",
    )
    withdrawal_requests: Mapped[list[ReferralWithdrawalRequest]] = relationship(back_populates="user", lazy="noload")
    feed_remix_payouts: Mapped[list["FeedRemixPayout"]] = relationship(foreign_keys="FeedRemixPayout.source_user_id", back_populates="source_user", lazy="noload")


class BroadcastRun(Base):
    __tablename__ = "broadcast_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('preparing', 'queued', 'running', 'completed')",
            name="ck_broadcast_runs_status",
        ),
        CheckConstraint(
            "report_status IN ('pending', 'sent')",
            name="ck_broadcast_runs_report_status",
        ),
        Index("ix_broadcast_runs_due", "status", "scheduled_for"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    segment: Mapped[str] = mapped_column(String(16), nullable=False)
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="preparing")
    selected_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    preselection_skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    report_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    report_message_id: Mapped[int | None] = mapped_column(Integer)
    report_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    report_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    report_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    deliveries: Mapped[list["BroadcastDelivery"]] = relationship(
        back_populates="run",
        lazy="noload",
    )


class BroadcastDelivery(Base):
    __tablename__ = "broadcast_deliveries"
    __table_args__ = (
        UniqueConstraint("run_id", "user_id", name="uq_broadcast_delivery_run_user"),
        UniqueConstraint("run_id", "tg_id", name="uq_broadcast_delivery_run_tg"),
        CheckConstraint(
            "status IN ('pending', 'retry_wait', 'sending', 'delivered', 'skipped', 'failed', 'uncertain')",
            name="ck_broadcast_deliveries_status",
        ),
        Index("ix_broadcast_deliveries_run_status", "run_id", "status", "id"),
        Index("ix_broadcast_deliveries_status_attempt", "status", "last_attempt_at"),
        Index("ix_broadcast_deliveries_retry_due", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("broadcast_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    telegram_message_id: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_detail: Mapped[str | None] = mapped_column(String(256))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    run: Mapped[BroadcastRun] = relationship(back_populates="deliveries", lazy="noload")
    user: Mapped[User] = relationship(lazy="noload")


class WebAuthCode(Base):
    __tablename__ = "web_auth_codes"
    __table_args__ = (
        UniqueConstraint("contact_type", "contact", "code_hash", name="uq_web_auth_codes_contact_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contact_type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    contact: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Generation(Base):
    __tablename__ = "generations"
    __table_args__ = (
        Index(
            "ix_generations_user_history",
            "user_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    task_id: Mapped[str | None] = mapped_column(String(256), index=True)  # KIE task id
    image_session_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("image_sessions.id"),
        nullable=True,
        index=True,
    )
    parent_generation_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("generations.id"),
        nullable=True,
    )
    action_type: Mapped[ImageGenerationAction | None] = mapped_column(
        Enum(ImageGenerationAction),
        nullable=True,
    )
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    gen_type: Mapped[GenerationType] = mapped_column(Enum(GenerationType), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    result_url: Mapped[str | None] = mapped_column(Text)
    result_urls: Mapped[str | None] = mapped_column(Text)
    input_params: Mapped[str | None] = mapped_column(Text)
    is_public_feed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_prompt_library: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source_feed_gen_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("generations.id"), nullable=True
    )
    likes_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    shares_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    credits_spent: Mapped[float] = mapped_column(Float, default=0, nullable=False)
    status: Mapped[GenerationStatus] = mapped_column(
        Enum(GenerationStatus), default=GenerationStatus.pending, nullable=False
    )
    error_msg: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="generations", lazy="noload")



class TrendRunClaim(Base):
    """Durable, user-scoped guard before a potentially paid trend submission."""

    __tablename__ = "trend_run_claims"
    __table_args__ = (
        UniqueConstraint("user_id", "request_key", name="uq_trend_run_claim_user_key"),
        Index(
            "uq_trend_run_claim_single_unlinked_user",
            "user_id",
            unique=True,
            postgresql_where=text("generation_id IS NULL"),
            sqlite_where=text("generation_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    trend_id: Mapped[int] = mapped_column(Integer, nullable=False)
    generation_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("generations.id"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())



class FeedRemixClaim(Base):
    """Unique paid feed-remix submission owned by exactly one user."""

    __tablename__ = "feed_remix_claims"
    __table_args__ = (
        UniqueConstraint("user_id", "request_key", name="uq_feed_remix_claim_user_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_generation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    generation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("generations.id"),
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )


class ImageSession(Base):
    """Saved image generation settings for iterative Syntx-like workflow."""

    __tablename__ = "image_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    model: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), default="text", nullable=False)
    aspect_ratio: Mapped[str | None] = mapped_column(String(32))
    quality: Mapped[str] = mapped_column(String(32), default="basic", nullable=False)
    count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    base_prompt: Mapped[str | None] = mapped_column(Text)
    last_prompt: Mapped[str | None] = mapped_column(Text)
    # NULL includes all historical sessions: absence of lineage is not proof
    # that saved text belongs to the session owner. Set only at audited inputs.
    prompt_provenance: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reference_file_id: Mapped[str | None] = mapped_column(Text)
    reference_file_ids: Mapped[str | None] = mapped_column(Text)
    reference_url: Mapped[str | None] = mapped_column(Text)
    reference_urls: Mapped[str | None] = mapped_column(Text)
    last_result_url: Mapped[str | None] = mapped_column(Text)
    last_generation_id: Mapped[int | None] = mapped_column(Integer)

    status: Mapped[ImageSessionStatus] = mapped_column(
        Enum(ImageSessionStatus),
        default=ImageSessionStatus.active,
        nullable=False,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped["User"] = relationship(lazy="noload")


class SunoVoice(Base):
    """User-owned Suno custom voice created through KIE.AI voice verification."""

    __tablename__ = "suno_voices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    style: Mapped[str | None] = mapped_column(String(256))
    source_audio_url: Mapped[str] = mapped_column(Text, nullable=False)
    verify_audio_url: Mapped[str | None] = mapped_column(Text)
    validate_task_id: Mapped[str | None] = mapped_column(String(256), index=True)
    voice_task_id: Mapped[str | None] = mapped_column(String(256), index=True)
    voice_id: Mapped[str | None] = mapped_column(String(256), index=True)
    validate_phrase: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(8), default="en", nullable=False, server_default="en")
    vocal_start_s: Mapped[float] = mapped_column(Float, default=0.0, nullable=False, server_default="0")
    vocal_end_s: Mapped[float] = mapped_column(Float, default=10.0, nullable=False, server_default="10")
    singer_skill_level: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), default="validating", nullable=False, index=True)
    error_msg: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped["User"] = relationship(back_populates="suno_voices", lazy="noload")


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    credits: Mapped[float] = mapped_column(Float, nullable=False)
    provider: Mapped[PaymentProvider] = mapped_column(Enum(PaymentProvider), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(256), unique=True)  # payment provider id
    status: Mapped[TransactionStatus] = mapped_column(
        Enum(TransactionStatus), default=TransactionStatus.pending, nullable=False
    )
    provider_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    provider_currency: Mapped[str | None] = mapped_column(String(3))
    refunded_amount_minor: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    refunded_credits: Mapped[float] = mapped_column(Float, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="transactions", lazy="noload")


class PaymentRefundNotice(Base):
    """A verified full refund may arrive before its local transaction exists."""
    __tablename__ = "payment_refund_notices"
    external_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PaymentRefundEvent(Base):
    """One immutable cumulative provider refund, committed with both ledgers."""

    __tablename__ = "payment_refund_events"
    __table_args__ = (
        UniqueConstraint("transaction_id", "cumulative_amount_minor", name="uq_payment_refund_cumulative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transaction_id: Mapped[int] = mapped_column(Integer, ForeignKey("transactions.id"), nullable=False, index=True)
    cumulative_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    credits_delta: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PromoCode(Base):
    __tablename__ = "promo_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    reward_type: Mapped[PromoRewardType] = mapped_column(Enum(PromoRewardType), nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    credits: Mapped[float] = mapped_column(Float, default=0, nullable=False)
    max_uses: Mapped[int | None] = mapped_column(Integer)
    max_redemptions: Mapped[int | None] = mapped_column(Integer)
    per_user_limit: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    uses_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    redeemed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    note: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_tg_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PromoRedemption(Base):
    __tablename__ = "promo_redemptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    promo_code_id: Mapped[int] = mapped_column(Integer, ForeignKey("promo_codes.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    transaction_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("transactions.id"), nullable=True, index=True)
    reward_type: Mapped[PromoRewardType] = mapped_column(Enum(PromoRewardType), nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)

    promo_code: Mapped[PromoCode] = relationship(lazy="noload")
    user: Mapped[User] = relationship(lazy="noload")
    transaction: Mapped[Transaction | None] = relationship(lazy="noload")


class CreditLedgerEntry(Base):
    __tablename__ = "credit_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    delta: Mapped[float] = mapped_column(Float, nullable=False)
    balance_after: Mapped[float] = mapped_column(Float, nullable=False)
    entry_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source_type: Mapped[str | None] = mapped_column(String(64), index=True)
    source_id: Mapped[str | None] = mapped_column(String(128), index=True)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class ReferralCommissionLedger(Base):
    __tablename__ = "referral_commission_ledger"
    __table_args__ = (
        UniqueConstraint(
            "transaction_id",
            "recipient_user_id",
            "level",
            "event_type",
            "refund_key",
            name="uq_referral_commission_tx_recipient_level_event",
        ),
        Index("ix_referral_commission_recipient_created", "recipient_user_id", "created_at"),
        Index("ix_referral_commission_payer_created", "payer_user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transaction_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("transactions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    payer_user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    recipient_user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    rate: Mapped[float] = mapped_column(Float, nullable=False)
    payment_amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    balance_after_rub: Mapped[float] = mapped_column(Float, nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False, default="accrual", index=True)
    refund_key: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)

    transaction: Mapped[Transaction] = relationship(lazy="noload")
    payer_user: Mapped[User] = relationship(foreign_keys=[payer_user_id], lazy="noload")
    recipient_user: Mapped[User] = relationship(
        foreign_keys=[recipient_user_id],
        back_populates="referral_commissions",
        lazy="noload",
    )


class ReferralLineageRepairBatch(Base):
    __tablename__ = "referral_lineage_repair_batches"
    __table_args__ = (
        CheckConstraint(
            "status IN ('applying', 'applied')",
            name="ck_referral_lineage_repair_status",
        ),
    )

    batch_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    operator: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    invalid_edge_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    changed_user_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    invalid_commission_rub: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    balance_debit_rub: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    unrecovered_rub: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    invalid_credit_credits: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    balance_debit_credits: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    unrecovered_credits: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    summary_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReferralLineageRepairRow(Base):
    __tablename__ = "referral_lineage_repair_rows"
    __table_args__ = (
        UniqueConstraint(
            "batch_key",
            "user_id",
            name="uq_referral_lineage_repair_batch_user",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("referral_lineage_repair_batches.batch_key", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    old_referrer_id: Mapped[int | None] = mapped_column(Integer)
    old_referrer_l2_id: Mapped[int | None] = mapped_column(Integer)
    old_referrer_l3_id: Mapped[int | None] = mapped_column(Integer)
    new_referrer_id: Mapped[int | None] = mapped_column(Integer)
    new_referrer_l2_id: Mapped[int | None] = mapped_column(Integer)
    new_referrer_l3_id: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ReferralFinanceRepairRow(Base):
    __tablename__ = "referral_finance_repair_rows"
    __table_args__ = (
        UniqueConstraint(
            "batch_key",
            "transaction_id",
            "recipient_user_id",
            "level",
            name="uq_referral_finance_repair_batch_event",
        ),
        Index("ix_referral_finance_repair_rows_recipient", "recipient_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("referral_lineage_repair_batches.batch_key", ondelete="RESTRICT"),
        nullable=False,
    )
    transaction_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    payer_user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    recipient_user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    balance_debit_rub: Mapped[float] = mapped_column(Float, nullable=False)
    unrecovered_rub: Mapped[float] = mapped_column(Float, nullable=False)
    reversal_ledger_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("referral_commission_ledger.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ReferralCreditRepairRow(Base):
    __tablename__ = "referral_credit_repair_rows"
    __table_args__ = (
        UniqueConstraint(
            "original_ledger_id",
            name="uq_referral_credit_repair_original_ledger",
        ),
        UniqueConstraint(
            "reversal_ledger_id",
            name="uq_referral_credit_repair_reversal_ledger",
        ),
        Index("ix_referral_credit_repair_rows_user", "user_id"),
        CheckConstraint(
            "amount_credits > 0",
            name="ck_referral_credit_repair_positive_amount",
        ),
        CheckConstraint(
            "balance_debit_credits >= 0 AND unrecovered_credits >= 0",
            name="ck_referral_credit_repair_nonnegative_allocation",
        ),
        CheckConstraint(
            "abs(amount_credits - balance_debit_credits - unrecovered_credits) <= 0.000001",
            name="ck_referral_credit_repair_allocation_total",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("referral_lineage_repair_batches.batch_key", ondelete="RESTRICT"),
        nullable=False,
    )
    original_ledger_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("credit_ledger.id", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    entry_type: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_credits: Mapped[float] = mapped_column(Float, nullable=False)
    balance_debit_credits: Mapped[float] = mapped_column(Float, nullable=False)
    unrecovered_credits: Mapped[float] = mapped_column(Float, nullable=False)
    reversal_ledger_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("credit_ledger.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ReferralWithdrawalRequest(Base):
    __tablename__ = "referral_withdrawal_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    payout_details: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[WithdrawalStatus] = mapped_column(
        Enum(WithdrawalStatus),
        default=WithdrawalStatus.pending,
        nullable=False,
        index=True,
    )
    admin_tg_id: Mapped[int | None] = mapped_column(BigInteger)
    admin_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="withdrawal_requests", lazy="noload")


class FeedRemixPayout(Base):
    __tablename__ = "feed_remix_payouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    generation_id: Mapped[int] = mapped_column(Integer, ForeignKey("generations.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    source_generation_id: Mapped[int] = mapped_column(Integer, ForeignKey("generations.id", ondelete="CASCADE"), nullable=False, index=True)
    source_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    remixer_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    credits_spent: Mapped[float] = mapped_column(Float, nullable=False)
    amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)

    generation: Mapped[Generation] = relationship(foreign_keys=[generation_id], lazy="noload")
    source_generation: Mapped[Generation] = relationship(foreign_keys=[source_generation_id], lazy="noload")
    source_user: Mapped[User] = relationship(foreign_keys=[source_user_id], back_populates="feed_remix_payouts", lazy="noload")
    remixer_user: Mapped[User] = relationship(foreign_keys=[remixer_user_id], lazy="noload")


class PricePlan(Base):
    """Редактируемый прайс-лист — управляется через /admin."""

    __tablename__ = "price_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)  # e.g. "credits_100"
    label: Mapped[str] = mapped_column(String(128), nullable=False)            # "100 кредитов"
    credits: Mapped[float] = mapped_column(Float, nullable=False)
    price_rub: Mapped[float] = mapped_column(Float, nullable=False)
    price_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    tribute_products: Mapped[list["TributeProduct"]] = relationship(lazy="raise")


class TributeProduct(Base):
    """Retained product offer. Economic terms are immutable per provider ID."""
    __tablename__ = "tribute_products"
    __table_args__ = (
        Index("uq_tribute_active_plan", "plan_key", unique=True, postgresql_where=text("enabled")),
    )
    product_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    plan_key: Mapped[str] = mapped_column(String(64), ForeignKey("price_plans.key"), nullable=False, index=True)
    payment_url: Mapped[str] = mapped_column(Text, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    credits: Mapped[float] = mapped_column(Float, nullable=False)
    amount_rub: Mapped[float] = mapped_column(Float, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class TributeProductAudit(Base):
    __tablename__ = "tribute_product_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("tribute_products.product_id"), nullable=False, index=True)
    previous: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    current: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    admin_tg_id: Mapped[int | None] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ModelCost(Base):
    """Стоимость генерации в кредитах — редактируется через /admin."""

    __tablename__ = "model_costs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    gen_type: Mapped[GenerationType] = mapped_column(Enum(GenerationType), nullable=False)
    credits: Mapped[float] = mapped_column(Float, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ProviderRoutingSetting(Base):
    """Authenticated, audited runtime model routing; secrets remain in environment."""

    __tablename__ = "provider_routing_settings"

    model_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    primary_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ProviderRoutingAudit(Base):
    __tablename__ = "provider_routing_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    previous_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    new_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    changed_by_admin_tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class QwenRoutingSetting(Base):
    """Audited provider choice for an APIX Qwen-facing user workflow."""

    __tablename__ = "qwen_routing_settings"

    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    primary_provider: Mapped[str] = mapped_column(String(16), nullable=False)
    backup_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class QwenRoutingAudit(Base):
    __tablename__ = "qwen_routing_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    previous_primary_provider: Mapped[str] = mapped_column(String(16), nullable=False)
    previous_backup_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    new_primary_provider: Mapped[str] = mapped_column(String(16), nullable=False)
    new_backup_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    changed_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    changed_by_operator: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ImageRecoveryPolicy(Base):
    """Admin-managed customer refund SLA, scoped to an image provider."""

    __tablename__ = "image_recovery_policies"

    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    auto_refund_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ImageRecoveryPolicyAudit(Base):
    __tablename__ = "image_recovery_policy_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    previous_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    new_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_by_admin_tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class FeedRecipeIdentityPolicy(Base):
    """Admin-managed identity instruction for public image recipe repeats."""

    __tablename__ = "feed_recipe_identity_policy"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instruction: Mapped[str] = mapped_column(Text, nullable=False)
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class FeedRecipeIdentityPolicyAudit(Base):
    __tablename__ = "feed_recipe_identity_policy_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    previous_instruction: Mapped[str] = mapped_column(Text, nullable=False)
    new_instruction: Mapped[str] = mapped_column(Text, nullable=False)
    changed_by_admin_tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserImageModelUnlimited(Base):
    """Админское право на бесплатные генерации конкретной image-моделью."""

    __tablename__ = "user_image_model_unlimited"
    __table_args__ = (
        UniqueConstraint("user_id", "model_key", name="uq_user_image_model_unlimited"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    model_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("model_costs.model_key", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    created_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ── Marketplace промптов ───────────────────────────────────────────────────────

class PromptCategory(str, enum.Enum):
    art = "art"
    business = "business"
    marketing = "marketing"
    photo = "photo"
    other = "other"

    def label(self) -> str:
        return {
            "art": "🎨 Арт",
            "business": "💼 Бизнес",
            "marketing": "📣 Маркетинг",
            "photo": "📸 Фото",
            "other": "🗂 Разное",
        }[self.value]


class PromptStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    deactivated = "deactivated"


class TrendCategoryCatalogState(Base):
    """Single-row revision guard for the administrator-managed trend catalog."""

    __tablename__ = "trend_category_catalog_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TrendCategory(Base):
    __tablename__ = "trend_categories"
    __table_args__ = (
        UniqueConstraint("key", name="uq_trend_categories_key"),
        UniqueConstraint("sort_order", name="uq_trend_categories_sort_order"),
        CheckConstraint("length(key) BETWEEN 1 AND 32", name="ck_trend_categories_key_length"),
        CheckConstraint("length(title) BETWEEN 1 AND 80", name="ck_trend_categories_title_length"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Public keys are immutable, lowercase ASCII identifiers. Mutation services
    # validate the alphabet; the database also protects length and uniqueness.
    key: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(80), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)
    is_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TrendCategoryAudit(Base):
    """Immutable category mutation and legacy-resolution evidence."""

    __tablename__ = "trend_category_audit"
    __table_args__ = (
        CheckConstraint("length(action) BETWEEN 1 AND 32", name="ck_trend_category_audit_action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("trend_categories.id", ondelete="SET NULL"), nullable=True, index=True
    )
    category_key: Mapped[str] = mapped_column(String(32), nullable=False)
    target_prompt_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user_prompts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actor_operator: Mapped[str | None] = mapped_column(String(128), nullable=True)
    catalog_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserPrompt(Base):
    __tablename__ = "user_prompts"
    __table_args__ = (
        Index(
            "ix_user_prompts_trend_category_public_created_id",
            "trend_category_id",
            "is_public",
            "created_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    author_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(60), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[PromptCategory] = mapped_column(Enum(PromptCategory), nullable=False)
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False)
    preview_url: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(64))
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, nullable=False)
    # Explicit personalization schema for curated trends. NULL keeps legacy
    # prompts eligible for {{Field}} auto-discovery; [] explicitly disables it.
    trend_user_fields: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    trend_category_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("trend_categories.id", ondelete="RESTRICT"),
        nullable=True,
    )
    likes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_public: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[PromptStatus] = mapped_column(
        Enum(PromptStatus), default=PromptStatus.pending, nullable=False, index=True
    )
    reject_reason: Mapped[str | None] = mapped_column(String(500))
    ai_moderation_decision: Mapped[str | None] = mapped_column(String(32))
    ai_moderation_risk: Mapped[str | None] = mapped_column(String(16))
    ai_moderation_reason: Mapped[str | None] = mapped_column(String(500))
    ai_moderation_recommendation: Mapped[str | None] = mapped_column(String(500))
    ai_moderation_raw: Mapped[str | None] = mapped_column(Text)
    ai_moderated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    uses_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    author: Mapped["User"] = relationship(lazy="noload")
    trend_category_record: Mapped["TrendCategory | None"] = relationship(lazy="noload")


class PromptLike(Base):
    __tablename__ = "prompt_likes"
    __table_args__ = (
        UniqueConstraint("user_id", "prompt_id", name="uq_prompt_likes_user_prompt"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    prompt_id: Mapped[int] = mapped_column(Integer, ForeignKey("user_prompts.id"), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped["User"] = relationship(lazy="noload")
    prompt: Mapped["UserPrompt"] = relationship(lazy="noload")


class WinterThemePolicy(Base):
    __tablename__ = "winter_theme_policy"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_winter_theme_singleton"),
        CheckConstraint("revision >= 0", name="ck_winter_theme_revision"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class WinterThemeAudit(Base):
    __tablename__ = "winter_theme_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    previous_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    new_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    changed_by_admin_tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Kling4AccessPolicy(Base):
    """Kling 4 rollout; absence is an admin-only preview."""
    __tablename__ = 'kling4_access_policy'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Kling4AccessAudit(Base):
    __tablename__ = 'kling4_access_audit'
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    previous_audience: Mapped[str] = mapped_column(String(16), nullable=False)
    new_audience: Mapped[str] = mapped_column(String(16), nullable=False)
    changed_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    changed_by_operator: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Kling4Intent(Base):
    """One durable paid submission per user intent, including process restarts."""
    __tablename__ = 'kling4_intents'
    intent_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey('users.id'), nullable=False)
    generation_id: Mapped[int] = mapped_column(Integer, ForeignKey('generations.id'), nullable=False, unique=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HappyWanIntent(Base):
    """Owner-scoped identity for one paid HappyWan job across restarts."""
    __tablename__ = "happywan_intents"
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), primary_key=True)
    intent_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    generation_id: Mapped[int] = mapped_column(Integer, ForeignKey("generations.id"), nullable=False, unique=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HappyWanTrendPublication(Base):
    """Private, immutable recipe revision; lock the parent trend to publish."""
    __tablename__ = "happywan_trend_publications"
    __table_args__ = (
        CheckConstraint("revision >= 1", name="ck_happywan_trend_publication_revision"),
    )
    trend_id: Mapped[int] = mapped_column(ForeignKey("user_prompts.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    recipe: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    published_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class HappyWanTrendAsset(Base):
    """An explicit public-recipe reuse grant for a newly uploaded private object."""
    __tablename__ = "happywan_trend_assets"
    __table_args__ = (
        CheckConstraint("kind IN ('image','video','audio')", name="ck_happywan_trend_asset_kind"),
        CheckConstraint("byte_size > 0", name="ck_happywan_trend_asset_size"),
        CheckConstraint("rights_confirmed", name="ck_happywan_trend_asset_rights"),
    )
    trend_id: Mapped[int] = mapped_column(ForeignKey("user_prompts.id"), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(5), nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    rights_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    granted_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))


class HappyWanCanaryUse(Base):
    """One-use production synthetic run; never provisioned by migrations."""
    __tablename__ = "happywan_canary_uses"
    trial_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    trend_id: Mapped[int] = mapped_column(ForeignKey("user_prompts.id"), nullable=False)
    generation_id: Mapped[int] = mapped_column(ForeignKey("generations.id"), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WanRoutingSetting(Base):
    __tablename__ = "wan_routing_settings"
    __table_args__ = (
        CheckConstraint("model_key IN ('wan/3-0-video','wan/3-0-video-prime')", name="ck_wan_route_model"),
        CheckConstraint("policy IN ('neironych_kie','kie_neironych','neironych_only','kie_only')", name="ck_wan_route_policy"),
        CheckConstraint("revision >= 0", name="ck_wan_route_revision"),
    )
    model_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    policy: Mapped[str] = mapped_column(String(24), nullable=False)
    neironych_model_id: Mapped[str] = mapped_column(String(80), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_by_admin_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class WanRoutingAudit(Base):
    __tablename__ = "wan_routing_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    previous_policy: Mapped[str] = mapped_column(String(24), nullable=False)
    new_policy: Mapped[str] = mapped_column(String(24), nullable=False)
    previous_model_id: Mapped[str] = mapped_column(String(80), nullable=False)
    new_model_id: Mapped[str] = mapped_column(String(80), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_by_admin_tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class HappyWanFeedRevision(Base):
    __tablename__ = "happywan_feed_revisions"
    generation_id: Mapped[int] = mapped_column(ForeignKey("generations.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    recipe: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    grants: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlatformIdentity(Base):
    """Existing Telegram account mapping only; no account or wallet creation."""
    __tablename__ = "account_platform_identities"
    __table_args__ = (
        UniqueConstraint("platform", "subject", name="uq_platform_identity_subject"),
        UniqueConstraint("user_id", "platform", name="uq_platform_identity_user"),
        CheckConstraint("platform = 'max'", name="ck_platform_identity_max"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    subject: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class IdentityLinkChallenge(Base):
    __tablename__ = "identity_link_challenges"
    __table_args__ = (
        CheckConstraint("state IN ('pending_tg','pending_max','linked','expired','cancelled')", name="ck_identity_link_state"),
        Index("ix_identity_link_actor_expiry", "max_subject", "expires_at"),
        Index("uq_identity_link_active_actor", "max_subject", unique=True,
              postgresql_where=text("state IN ('pending_tg','pending_max')"),
              sqlite_where=text("state IN ('pending_tg','pending_max')")),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    max_subject: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tg_user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class InternalRequestNonce(Base):
    __tablename__ = "internal_request_nonces"
    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    nonce: Mapped[str] = mapped_column(String(32), primary_key=True)
    actor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class InternalRateBucket(Base):
    __tablename__ = "internal_rate_buckets"
    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    window: Mapped[int] = mapped_column(BigInteger, primary_key=True, index=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
