# db/repository.py
from __future__ import annotations

import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from inspect import isawaitable
from typing import Literal
from urllib.parse import urlparse

from sqlalchemy import Date, cast, delete, desc, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from api.kling4_contract import KLING4_MODELS
from api.public_files import mirror_url, public_url_is_available
from core.config import settings
from core.model_pricing import image_pricing_keys, pricing_variant_key, video_pricing_keys
from core.reporting_time import moscow_day_bounds_utc
from core.seedance_reconciliation import RECONCILIATION_KEY
from core.telegram_identity import positive_telegram_id
from db.feed_publication import revoke_feed_repeat
from db.models import (
    CreditLedgerEntry,
    FeedRemixPayout,
    Generation,
    GenerationStatus,
    GenerationType,
    ImageGenerationAction,
    ImageSession,
    ImageSessionStatus,
    ModelCost,
    PaymentProvider,
    PricePlan,
    PromoCode,
    PromoRedemption,
    PromoRewardType,
    ReferralCommissionLedger,
    ReferralWithdrawalRequest,
    SunoVoice,
    Transaction,
    TransactionStatus,
    User,
    UserImageModelUnlimited,
    WebAuthCode,
    WithdrawalStatus,
)
from db.payment_reporting import net_paid_amount_expr
from db.repeat_lookup import parse_input_params

logger = logging.getLogger(__name__)

ACTIVE_GENERATION_WINDOW = timedelta(minutes=45)
EXPIRED_FEED_MEDIA_HOSTS = {"tempfile.aiquickdraw.com"}
NEIRONYCH_VIDEO_NOTICE_KEY = "neironych_video_notice"
SEEDANCE_REFUND_PROVIDER_REVIEW_KEY = "seedance_refund_provider_review"
IMAGE_REFUND_PROVIDER_REVIEW_KEY = "image_refund_provider_review"


def _mark_video_notice_not_applicable(data: dict[str, object]) -> None:
    data.update({
        "state": "not_applicable",
        "reason": "no_telegram_recipient",
        "not_applicable_at": datetime.now(timezone.utc).isoformat(),
    })
    for key in ("token", "claimed_at", "retry_at"):
        data.pop(key, None)


def _new_neironych_video_notice(kind: str, *, recipient: int | None) -> dict[str, object]:
    if kind not in {"done", "failed", "reconciliation"}:
        raise ValueError("Unsupported video notice kind")
    # Recovery details belong in operations diagnostics, not in customer chats.
    state = "suppressed" if kind == "reconciliation" else "pending"
    notice: dict[str, object] = {"kind": kind, "state": state, "attempts": 0}
    if positive_telegram_id(recipient) is None:
        _mark_video_notice_not_applicable(notice)
    return notice


async def _video_notice_recipient_id(session: AsyncSession, user_id: int) -> int | None:
    raw = (await session.execute(select(User.tg_id).where(User.id == user_id))).scalar_one_or_none()
    return positive_telegram_id(raw)


async def video_notice_recipient_for_generation(session: AsyncSession, gen_id: int) -> int | None:
    raw = (await session.execute(select(User.tg_id).join(Generation, Generation.user_id == User.id)
                                 .where(Generation.id == gen_id))).scalar_one_or_none()
    return positive_telegram_id(raw)


async def _new_video_notice_for_user(session: AsyncSession, user_id: int, kind: str) -> dict[str, object]:
    return _new_neironych_video_notice(kind, recipient=await _video_notice_recipient_id(session, user_id))


def _feed_media_url_is_available(url: str | None) -> bool:
    if not public_url_is_available(url):
        return False
    if url and urlparse(url).netloc.lower() in EXPIRED_FEED_MEDIA_HOSTS:
        return False
    return True


async def _publish_generation_update(gen: Generation | None) -> None:
    if not gen:
        return
    try:
        from api.realtime import publish_generation_event

        await publish_generation_event(gen)
    except Exception as exc:
        logger.warning("Failed to publish realtime generation event gen=%s: %s", getattr(gen, "id", None), exc)


def feed_remix_royalty_credits(credits_spent: float | int) -> float:
    value = Decimal(str(credits_spent or 0))
    if value <= 0:
        return 0.0
    royalty = (value * Decimal("0.05")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return float(royalty)


async def credit_feed_remix_payout(
    session: AsyncSession,
    *,
    generation: Generation,
    source_generation: Generation,
) -> float:
    existing = await session.execute(
        select(FeedRemixPayout.id).where(FeedRemixPayout.generation_id == generation.id)
    )
    if existing.scalar_one_or_none() is not None:
        return 0.0

    rub_per_credit = await _active_price_plan_rub_per_credit(session)
    amount_rub = feed_remix_royalty_rub(generation.credits_spent, rub_per_credit)
    if amount_rub <= 0:
        return 0.0

    payout = FeedRemixPayout(
        generation_id=generation.id,
        source_generation_id=source_generation.id,
        source_user_id=source_generation.user_id,
        remixer_user_id=generation.user_id,
        credits_spent=float(generation.credits_spent or 0.0),
        amount_rub=amount_rub,
    )
    session.add(payout)
    await session.execute(
        update(User)
        .where(User.id == source_generation.user_id)
        .values(referral_balance=User.referral_balance + amount_rub)
    )
    await session.commit()
    return amount_rub


@dataclass(frozen=True)
class ImageGenerationCharge:
    allowed: bool
    charged_credits: float
    unlimited: bool


@dataclass(frozen=True)
class FeedGenerationCard:
    generation: Generation
    username: str | None
    full_name: str | None
    author_photo_url: str | None
    aspect_ratio: str | None
    quality: str | None
    count: int | None
    reference_url: str | None
    reference_urls: str | None
    remix_count: int
    score: float


@dataclass(frozen=True)
class ReferralLeader:
    user: User
    l1_count: int
    l2_count: int
    l3_count: int

    @property
    def total_count(self) -> float:
        return self.l1_count + self.l2_count + self.l3_count


@dataclass(frozen=True)
class ReferralChildStats:
    user: User
    generations_count: int
    paid_rub: float


@dataclass(frozen=True)
class ReferralCommissionView:
    entry: ReferralCommissionLedger
    payer: User
    transaction: Transaction


@dataclass(frozen=True)
class ReferralBindingView:
    user: User
    referrer: User | None
    referrer_l2: User | None
    referrer_l3: User | None
    generations_count: int
    paid_rub: float


@dataclass(frozen=True)
class WithdrawalRequestView:
    request: ReferralWithdrawalRequest
    user: User


@dataclass(frozen=True)
class ReferralBalanceSnapshot:
    user: User
    total_earned: float
    pending_withdrawals: float
    available_to_withdraw: float


class InsufficientReferralBalanceError(ValueError):
    def __init__(self, available_amount: float):
        super().__init__(f"Insufficient referral balance: available={available_amount:.2f}")
        self.available_amount = available_amount


@dataclass(frozen=True)
class PromoRedeemResult:
    promo: PromoCode
    redemption: PromoRedemption
    credits_added: float
    discount_reserved: bool
    balance_after: float | None = None


# ─── User ────────────────────────────────────────────────────────────────────

async def get_user_by_tg_id(session: AsyncSession, tg_id: int | None) -> User | None:
    # A missing platform identity is not an account lookup key. SQLAlchemy
    # would interpret None as IS NULL once MAX-only accounts exist.
    if tg_id is None:
        return None
    result = await session.execute(select(User).where(User.tg_id == tg_id))
    return result.scalar_one_or_none()


async def touch_telegram_activity(
    session: AsyncSession,
    user: User,
    *,
    now: datetime | None = None,
    minimum_interval: timedelta = timedelta(minutes=5),
) -> None:
    now = now or datetime.now(timezone.utc)
    previous = getattr(user, "last_telegram_activity_at", None)
    if previous is not None:
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        if previous >= now - minimum_interval:
            return
    user.last_telegram_activity_at = now
    await session.commit()


async def get_user_by_username(session: AsyncSession, username: str) -> User | None:
    cleaned = username.strip().lstrip("@")
    if not cleaned:
        return None
    result = await session.execute(
        select(User).where(func.lower(User.username) == cleaned.lower())
    )
    return result.scalar_one_or_none()


async def get_user_by_id(session: AsyncSession, user_id: int) -> User | None:
    result = await session.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_referral_code(session: AsyncSession, code: str) -> User | None:
    result = await session.execute(select(User).where(User.referral_code == code, User.tg_id.is_not(None)))
    return result.scalar_one_or_none()


async def _insert_credit_ledger(
    session: AsyncSession,
    *,
    user_id: int,
    delta: float,
    balance_after: float,
    entry_type: str,
    source_type: str | None = None,
    source_id: str | None = None,
    note: str | None = None,
) -> None:
    session.add(CreditLedgerEntry(
        user_id=user_id,
        delta=delta,
        balance_after=balance_after,
        entry_type=entry_type,
        source_type=source_type,
        source_id=source_id,
        note=note,
    ))


async def create_user(
    session: AsyncSession,
    tg_id: int,
    username: str | None,
    full_name: str | None,
    welcome_credits: float,
    referrer: User | None = None,
    referrer_l2: User | None = None,
    referrer_l3: User | None = None,
    language: str = "ru",
) -> User:
    if tg_id is None:
        raise ValueError("Telegram identity is required")
    user = User(
        tg_id=tg_id,
        username=username,
        full_name=full_name,
        credits=welcome_credits,
        last_telegram_activity_at=datetime.now(timezone.utc),
        referral_code=secrets.token_urlsafe(8),
        referrer_id=referrer.id if referrer else None,
        referrer_l2_id=referrer_l2.id if referrer_l2 else None,
        referrer_l3_id=referrer_l3.id if referrer_l3 else None,
        language=language,
    )
    session.add(user)
    try:
        await session.flush()
        if welcome_credits:
            await _insert_credit_ledger(
                session,
                user_id=user.id,
                delta=welcome_credits,
                balance_after=welcome_credits,
                entry_type="welcome_bonus",
                source_type="user",
                source_id=str(tg_id),
                note="Welcome bonus credits on signup",
            )
        await session.commit()
        await session.refresh(user)
        logger.info("User created: tg_id=%s", tg_id)
        return user
    except IntegrityError as exc:
        await session.rollback()
        existing = await get_user_by_tg_id(session, tg_id)
        if existing is None:
            raise
        logger.warning("create_user race handled: tg_id=%s err=%s", tg_id, exc.__class__.__name__)
        return existing


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(select(User).where(User.email == email.lower()))
    return result.scalar_one_or_none()


async def get_user_by_phone(session: AsyncSession, phone: str) -> User | None:
    result = await session.execute(select(User).where(User.phone == phone))
    return result.scalar_one_or_none()


async def create_contact_user(
    session: AsyncSession,
    *,
    email: str | None = None,
    phone: str | None = None,
    full_name: str | None = None,
    welcome_credits: float = 0,
    referrer: User | None = None,
    referrer_l2: User | None = None,
    referrer_l3: User | None = None,
    language: str = "ru",
) -> User:
    for _ in range(8):
        pseudo_tg_id = -secrets.randbelow(9_000_000_000_000) - 1
        if await get_user_by_tg_id(session, pseudo_tg_id) is None:
            break
    else:
        raise RuntimeError("Could not allocate web user id")

    user = User(
        tg_id=pseudo_tg_id,
        email=email.lower() if email else None,
        phone=phone,
        full_name=full_name,
        credits=welcome_credits,
        referral_code=secrets.token_urlsafe(8),
        referrer_id=referrer.id if referrer else None,
        referrer_l2_id=referrer_l2.id if referrer_l2 else None,
        referrer_l3_id=referrer_l3.id if referrer_l3 else None,
        language=language,
    )
    session.add(user)
    await session.flush()
    if welcome_credits:
        await _insert_credit_ledger(
            session,
            user_id=user.id,
            delta=welcome_credits,
            balance_after=welcome_credits,
            entry_type="welcome_bonus",
            source_type="web_contact",
            source_id=email or phone or str(pseudo_tg_id),
            note="Welcome bonus credits on web signup",
        )
    await session.commit()
    await session.refresh(user)
    logger.info("Web contact user created: user_id=%s", user.id)
    return user


async def update_user_profile(
    session: AsyncSession,
    user_id: int,
    **values,
) -> User | None:
    allowed = {"username", "full_name", "email", "phone", "photo_url", "language"}
    clean_values = {key: value for key, value in values.items() if key in allowed}
    if not clean_values:
        return await get_user_by_id(session, user_id)
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(**clean_values)
    )
    await session.commit()
    return await get_user_by_id(session, user_id)


async def set_user_password_hash(
    session: AsyncSession,
    user_id: int,
    password_hash: str,
) -> User | None:
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(password_hash=password_hash, password_set_at=datetime.now(timezone.utc))
    )
    await session.commit()
    return await get_user_by_id(session, user_id)


async def create_web_auth_code(
    session: AsyncSession,
    *,
    contact_type: str,
    contact: str,
    code_hash: str,
    expires_at: datetime,
) -> WebAuthCode:
    code = WebAuthCode(
        contact_type=contact_type,
        contact=contact,
        code_hash=code_hash,
        expires_at=expires_at,
    )
    session.add(code)
    await session.commit()
    await session.refresh(code)
    return code


async def get_recent_web_auth_code(
    session: AsyncSession,
    *,
    contact_type: str,
    contact: str,
    now: datetime,
) -> WebAuthCode | None:
    result = await session.execute(
        select(WebAuthCode)
        .where(
            WebAuthCode.contact_type == contact_type,
            WebAuthCode.contact == contact,
            WebAuthCode.consumed_at.is_(None),
            WebAuthCode.expires_at > now,
        )
        .order_by(desc(WebAuthCode.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def consume_active_web_auth_codes(
    session: AsyncSession,
    *,
    contact_type: str,
    contact: str,
    now: datetime,
) -> None:
    await session.execute(
        update(WebAuthCode)
        .where(
            WebAuthCode.contact_type == contact_type,
            WebAuthCode.contact == contact,
            WebAuthCode.consumed_at.is_(None),
            WebAuthCode.expires_at > now,
        )
        .values(consumed_at=now)
    )
    await session.commit()


async def get_active_web_auth_code(
    session: AsyncSession,
    *,
    contact_type: str,
    contact: str,
    code_hash: str,
    now: datetime,
) -> WebAuthCode | None:
    result = await session.execute(
        select(WebAuthCode)
        .where(
            WebAuthCode.contact_type == contact_type,
            WebAuthCode.contact == contact,
            WebAuthCode.code_hash == code_hash,
            WebAuthCode.consumed_at.is_(None),
            WebAuthCode.expires_at > now,
            WebAuthCode.attempts < 5,
        )
        .order_by(desc(WebAuthCode.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def consume_web_auth_code(session: AsyncSession, code_id: int, *, now: datetime) -> None:
    await session.execute(
        update(WebAuthCode)
        .where(WebAuthCode.id == code_id, WebAuthCode.consumed_at.is_(None))
        .values(consumed_at=now)
    )
    await session.commit()


async def increment_web_auth_attempts(
    session: AsyncSession,
    *,
    contact_type: str,
    contact: str,
    now: datetime,
) -> None:
    await session.execute(
        update(WebAuthCode)
        .where(
            WebAuthCode.contact_type == contact_type,
            WebAuthCode.contact == contact,
            WebAuthCode.consumed_at.is_(None),
            WebAuthCode.expires_at > now,
        )
        .values(attempts=WebAuthCode.attempts + 1)
    )
    await session.commit()


async def bind_user_telegram(
    session: AsyncSession,
    *,
    user_id: int,
    tg_id: int,
    username: str | None = None,
    full_name: str | None = None,
    photo_url: str | None = None,
) -> User | None:
    # This legacy web↔Telegram linker never creates/claims a future MAX-only
    # canonical account. Such a conflict requires its own verified migration.
    if tg_id is None:
        return None
    tg_is_free = ~select(User.id).where(User.tg_id == tg_id, User.id != user_id).exists()
    try:
        result = await session.execute(
            update(User)
            .where(User.id == user_id, User.tg_id.is_not(None))
            .where(or_(User.tg_id == tg_id, tg_is_free))
            .values(
                tg_id=tg_id,
                username=username,
                full_name=full_name,
                photo_url=photo_url,
            )
            .returning(User)
        )
        user = result.scalar_one_or_none()
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return None
    if user:
        await session.refresh(user)
    return user


async def set_user_language(session: AsyncSession, user_id: int, language: str) -> None:
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(language=language)
    )
    await session.commit()


async def set_user_photo_url(session: AsyncSession, user_id: int, photo_url: str | None) -> User | None:
    result = await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(photo_url=photo_url)
        .returning(User)
    )
    user = result.scalar_one_or_none()
    await session.commit()
    if user:
        await session.refresh(user)
    return user


async def add_credits(
    session: AsyncSession,
    user_id: int,
    amount: float,
    *,
    entry_type: str = "adjustment",
    source_type: str | None = None,
    source_id: str | None = None,
    note: str | None = None,
) -> float:
    result = await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(credits=User.credits + amount)
        .returning(User.credits)
    )
    new_balance = result.scalar_one()
    await _insert_credit_ledger(
        session,
        user_id=user_id,
        delta=amount,
        balance_after=new_balance,
        entry_type=entry_type,
        source_type=source_type,
        source_id=source_id,
        note=note,
    )
    await session.commit()
    return new_balance


async def record_referral_commission(
    session: AsyncSession,
    *,
    transaction_id: int,
    payer_user_id: int,
    recipient_user_id: int,
    level: int,
    rate: float,
    payment_amount_rub: float,
    amount_rub: float,
    event_type: str,
) -> ReferralCommissionLedger | None:
    """Atomically write a referral commission event and mutate referral balance once.

    The unique ledger key is the idempotency guard. Duplicate webhook/reconcile
    delivery returns None and does not touch the balance.
    """
    if level not in {1, 2, 3}:
        raise ValueError("Referral commission level must be 1..3")
    if event_type not in {"accrual", "reversal"}:
        raise ValueError("Unsupported referral commission event type")
    if rate < 0 or rate > 1:
        raise ValueError("Referral commission rate must be between 0 and 1")

    # Serialize accrual with refund before taking any wallet row locks.
    # A callback arriving after a refund must not resurrect a commission.
    tx = await session.scalar(
        select(Transaction).where(Transaction.id == transaction_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if tx is None or tx.user_id != payer_user_id:
        await session.rollback()
        raise ValueError("Referral transaction/payer mismatch")
    if event_type == "accrual" and tx.status != TransactionStatus.paid:
        await session.commit()
        return None
    recipients = set((await session.scalars(
        select(ReferralCommissionLedger.recipient_user_id)
        .where(ReferralCommissionLedger.transaction_id == transaction_id)
    )).all())
    recipients.update((payer_user_id, recipient_user_id))
    await session.execute(
        select(User.id).where(User.id.in_(sorted(recipients)))
        .order_by(User.id).with_for_update()
    )

    statement = (
        pg_insert(ReferralCommissionLedger)
        .values(
            transaction_id=int(transaction_id),
            payer_user_id=int(payer_user_id),
            recipient_user_id=int(recipient_user_id),
            level=int(level),
            rate=float(rate),
            payment_amount_rub=float(payment_amount_rub),
            amount_rub=float(amount_rub),
            balance_after_rub=0.0,
            event_type=event_type,
        )
        .on_conflict_do_nothing(
            constraint="uq_referral_commission_tx_recipient_level_event"
        )
        .returning(ReferralCommissionLedger.id)
    )
    entry_id = (await session.execute(statement)).scalar_one_or_none()
    if entry_id is None:
        await session.commit()
        return None

    balance_result = await session.execute(
        update(User)
        .where(User.id == recipient_user_id)
        .values(referral_balance=User.referral_balance + float(amount_rub))
        .returning(User.referral_balance)
    )
    new_balance = balance_result.scalar_one_or_none()
    if new_balance is None:
        await session.rollback()
        raise ValueError("Referral commission recipient not found")

    await session.execute(
        update(ReferralCommissionLedger)
        .where(ReferralCommissionLedger.id == entry_id)
        .values(balance_after_rub=float(new_balance))
    )
    if event_type == "accrual" and tx.refunded_amount_minor:
        from db.payment_refunds import reverse_referral_share

        await reverse_referral_share(
            session, tx, target=tx.refunded_amount_minor, original=tx.provider_amount_minor,
        )
    await session.commit()
    return await session.get(ReferralCommissionLedger, int(entry_id))


async def get_referral_commissions_for_transaction(
    session: AsyncSession,
    transaction_id: int,
    *,
    event_type: str = "accrual",
) -> list[ReferralCommissionLedger]:
    rows = await session.execute(
        select(ReferralCommissionLedger)
        .where(
            ReferralCommissionLedger.transaction_id == int(transaction_id),
            ReferralCommissionLedger.event_type == event_type,
        )
        .order_by(ReferralCommissionLedger.level, ReferralCommissionLedger.id)
    )
    return list(rows.scalars().all())


async def get_referral_commission_ledger(
    session: AsyncSession,
    recipient_user_id: int,
    *,
    limit: int = 50,
) -> list[ReferralCommissionView]:
    rows = await session.execute(
        select(ReferralCommissionLedger, User, Transaction)
        .join(User, User.id == ReferralCommissionLedger.payer_user_id)
        .join(Transaction, Transaction.id == ReferralCommissionLedger.transaction_id)
        .where(ReferralCommissionLedger.recipient_user_id == recipient_user_id)
        .order_by(desc(ReferralCommissionLedger.created_at), desc(ReferralCommissionLedger.id))
        .limit(max(1, min(int(limit), 200)))
    )
    return [
        ReferralCommissionView(entry=entry, payer=payer, transaction=transaction)
        for entry, payer, transaction in rows.all()
    ]


async def add_referral_balance(session: AsyncSession, user_id: int, amount_rub: float) -> float:
    result = await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(referral_balance=User.referral_balance + amount_rub)
        .returning(User.referral_balance)
    )
    await session.commit()
    return result.scalar_one()


async def spend_credits(
    session: AsyncSession,
    user_id: int,
    amount: float,
    *,
    entry_type: str = "spend",
    source_type: str | None = None,
    source_id: str | None = None,
    note: str | None = None,
) -> bool:
    """Atomically deduct credits. Returns False if not enough credits."""
    result = await session.execute(
        update(User)
        .where(User.id == user_id, User.credits >= amount)
        .values(credits=User.credits - amount)
        .returning(User.credits)
    )
    new_balance = result.scalar_one_or_none()
    if new_balance is None:
        await session.commit()
        return False
    await _insert_credit_ledger(
        session,
        user_id=user_id,
        delta=-amount,
        balance_after=new_balance,
        entry_type=entry_type,
        source_type=source_type,
        source_id=source_id,
        note=note,
    )
    await session.commit()
    return True


# ─── Promo codes ─────────────────────────────────────────────────────────────

def normalize_promo_code(code: str) -> str:
    return (code or "").strip().upper()


async def get_promo_code(session: AsyncSession, code: str) -> PromoCode | None:
    normalized = normalize_promo_code(code)
    if not normalized:
        return None
    result = await session.execute(select(PromoCode).where(PromoCode.code == normalized))
    return result.scalar_one_or_none()


async def upsert_promo_code(
    session: AsyncSession,
    *,
    code: str,
    reward_type: PromoRewardType,
    value: float,
    max_uses: int | None = None,
    per_user_limit: int = 1,
    is_active: bool = True,
    note: str | None = None,
    expires_at: datetime | None = None,
) -> PromoCode:
    normalized = normalize_promo_code(code)
    promo = await get_promo_code(session, normalized)
    if promo:
        promo.reward_type = reward_type
        promo.value = value
        promo.credits = value if reward_type in {PromoRewardType.credits, PromoRewardType.free_generation} else 0.0
        promo.max_uses = max_uses
        promo.max_redemptions = max_uses
        promo.per_user_limit = max(1, int(per_user_limit or 1))
        promo.is_active = is_active
        promo.note = note
        promo.expires_at = expires_at
        promo.valid_until = expires_at
    else:
        promo = PromoCode(
            code=normalized,
            reward_type=reward_type,
            value=value,
            credits=value if reward_type in {PromoRewardType.credits, PromoRewardType.free_generation} else 0.0,
            max_uses=max_uses,
            max_redemptions=max_uses,
            per_user_limit=max(1, int(per_user_limit or 1)),
            is_active=is_active,
            note=note,
            expires_at=expires_at,
            valid_until=expires_at,
        )
        session.add(promo)
    await session.commit()
    await session.refresh(promo)
    return promo


async def get_active_discount_redemption(session: AsyncSession, user_id: int) -> PromoRedemption | None:
    result = await session.execute(
        select(PromoRedemption)
        .where(
            PromoRedemption.user_id == user_id,
            PromoRedemption.consumed_at.is_(None),
            PromoRedemption.reward_type.in_(
                (PromoRewardType.discount_percent, PromoRewardType.discount_amount)
            ),
        )
        .order_by(PromoRedemption.created_at.desc(), PromoRedemption.id.desc())
    )
    return result.scalars().first()


async def mark_promo_discount_consumed(
    session: AsyncSession,
    redemption_id: int,
    *,
    transaction_id: int,
) -> PromoRedemption | None:
    result = await session.execute(
        update(PromoRedemption)
        .where(
            PromoRedemption.id == redemption_id,
            PromoRedemption.consumed_at.is_(None),
        )
        .values(transaction_id=transaction_id, consumed_at=datetime.now(timezone.utc))
        .returning(PromoRedemption)
    )
    redemption = result.scalar_one_or_none()
    await session.commit()
    return redemption


async def redeem_promo_code(
    session: AsyncSession,
    *,
    user_id: int,
    code: str,
) -> PromoRedeemResult:
    normalized = normalize_promo_code(code)
    promo_result = await session.execute(
        select(PromoCode).where(PromoCode.code == normalized).with_for_update()
    )
    promo = promo_result.scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if not promo or not promo.is_active:
        raise ValueError("Промокод не найден или выключен.")
    expires_at = promo.expires_at or promo.valid_until
    if expires_at and expires_at <= now:
        raise ValueError("Срок действия промокода истёк.")
    max_uses = promo.max_uses if promo.max_uses is not None else promo.max_redemptions
    uses_count = max(promo.uses_count or 0, promo.redeemed_count or 0)
    if max_uses is not None and uses_count >= max_uses:
        raise ValueError("Лимит использований промокода уже закончился.")

    existing_result = await session.execute(
        select(func.count())
        .select_from(PromoRedemption)
        .where(PromoRedemption.promo_code_id == promo.id, PromoRedemption.user_id == user_id)
    )
    if int(existing_result.scalar_one() or 0) >= promo.per_user_limit:
        raise ValueError("Ты уже использовал(а) этот промокод.")

    reward_type = promo.reward_type
    credits_added = 0.0
    discount_reserved = reward_type in {PromoRewardType.discount_percent, PromoRewardType.discount_amount}
    consumed_at = None if discount_reserved else now

    if reward_type in {PromoRewardType.credits, PromoRewardType.free_generation}:
        credits_added = float(promo.value or promo.credits or 0)
        if credits_added <= 0:
            raise ValueError("Промокод настроен некорректно.")

    redemption = PromoRedemption(
        promo_code_id=promo.id,
        user_id=user_id,
        reward_type=reward_type,
        value=float(promo.value or 0),
        consumed_at=consumed_at,
    )
    session.add(redemption)
    promo.uses_count += 1
    promo.redeemed_count += 1

    balance_after: float | None = None
    if credits_added:
        balance_result = await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(credits=User.credits + credits_added)
            .returning(User.credits)
        )
        balance_after = balance_result.scalar_one()
        await _insert_credit_ledger(
            session,
            user_id=user_id,
            delta=credits_added,
            balance_after=balance_after,
            entry_type="promo_credit",
            source_type="promo_code",
            source_id=promo.code,
            note=f"Promo {promo.code}: {reward_type.value}",
        )

    await session.commit()
    await session.refresh(redemption)
    await session.refresh(promo)
    return PromoRedeemResult(
        promo=promo,
        redemption=redemption,
        credits_added=credits_added,
        discount_reserved=discount_reserved,
        balance_after=balance_after,
    )


async def count_users(session: AsyncSession) -> float:
    result = await session.execute(select(func.count()).select_from(User))
    return result.scalar_one()


async def get_all_user_ids(session: AsyncSession) -> list[int]:
    result = await session.execute(select(User.tg_id).where(User.is_banned.is_(False), User.tg_id > 0))
    return list(result.scalars().all())


async def get_broadcast_recipient_ids(session: AsyncSession, segment: str = "all") -> list[int]:
    from db import broadcast_repository

    return await broadcast_repository.get_recipient_ids(session, segment)


async def count_broadcast_non_telegram_users(
    session: AsyncSession,
    segment: str = "all",
) -> int:
    from db import broadcast_repository

    return await broadcast_repository.count_non_telegram_users(session, segment)


async def get_referral_leaders(session: AsyncSession, limit: int = 20) -> list[ReferralLeader]:
    l1 = (
        select(User.referrer_id.label("user_id"), func.count(User.id).label("count"))
        .where(User.referrer_id.is_not(None))
        .group_by(User.referrer_id)
        .subquery()
    )
    l2 = (
        select(User.referrer_l2_id.label("user_id"), func.count(User.id).label("count"))
        .where(User.referrer_l2_id.is_not(None))
        .group_by(User.referrer_l2_id)
        .subquery()
    )
    l3 = (
        select(User.referrer_l3_id.label("user_id"), func.count(User.id).label("count"))
        .where(User.referrer_l3_id.is_not(None))
        .group_by(User.referrer_l3_id)
        .subquery()
    )
    total = func.coalesce(l1.c.count, 0) + func.coalesce(l2.c.count, 0) + func.coalesce(l3.c.count, 0)
    result = await session.execute(
        select(
            User,
            func.coalesce(l1.c.count, 0),
            func.coalesce(l2.c.count, 0),
            func.coalesce(l3.c.count, 0),
        )
        .outerjoin(l1, l1.c.user_id == User.id)
        .outerjoin(l2, l2.c.user_id == User.id)
        .outerjoin(l3, l3.c.user_id == User.id)
        .where(total > 0)
        .order_by(desc(total), desc(User.created_at))
        .limit(limit)
    )
    return [
        ReferralLeader(user=user, l1_count=int(l1_count or 0), l2_count=int(l2_count or 0), l3_count=int(l3_count or 0))
        for user, l1_count, l2_count, l3_count in result.all()
    ]


async def count_user_referrals(session: AsyncSession, user_id: int) -> tuple[int, int, int]:
    result = await session.execute(
        select(
            select(func.count()).select_from(User).where(User.referrer_id == user_id).scalar_subquery(),
            select(func.count()).select_from(User).where(User.referrer_l2_id == user_id).scalar_subquery(),
            select(func.count()).select_from(User).where(User.referrer_l3_id == user_id).scalar_subquery(),
        )
    )
    l1, l2, l3 = result.one()
    return int(l1 or 0), int(l2 or 0), int(l3 or 0)


async def get_referral_children(
    session: AsyncSession,
    user_id: int,
    *,
    level: int = 1,
    limit: int = 20,
) -> list[ReferralChildStats]:
    ref_column = {
        1: User.referrer_id,
        2: User.referrer_l2_id,
        3: User.referrer_l3_id,
    }.get(level, User.referrer_id)
    gens = (
        select(Generation.user_id.label("user_id"), func.count(Generation.id).label("count"))
        .group_by(Generation.user_id)
        .subquery()
    )
    revenue = (
        select(Transaction.user_id.label("user_id"), func.coalesce(func.sum(net_paid_amount_expr()), 0).label("rub"))
        .where(Transaction.status == TransactionStatus.paid)
        .group_by(Transaction.user_id)
        .subquery()
    )
    result = await session.execute(
        select(
            User,
            func.coalesce(gens.c.count, 0),
            func.coalesce(revenue.c.rub, 0),
        )
        .outerjoin(gens, gens.c.user_id == User.id)
        .outerjoin(revenue, revenue.c.user_id == User.id)
        .where(ref_column == user_id)
        .order_by(desc(User.created_at))
        .limit(limit)
    )
    return [
        ReferralChildStats(user=user, generations_count=int(gens_count or 0), paid_rub=float(paid_rub or 0))
        for user, gens_count, paid_rub in result.all()
    ]


async def get_all_referral_bindings(
    session: AsyncSession,
    *,
    limit: int = 100,
) -> list[ReferralBindingView]:
    ref1 = aliased(User)
    ref2 = aliased(User)
    ref3 = aliased(User)
    gens = (
        select(Generation.user_id.label("user_id"), func.count(Generation.id).label("count"))
        .group_by(Generation.user_id)
        .subquery()
    )
    revenue = (
        select(Transaction.user_id.label("user_id"), func.coalesce(func.sum(net_paid_amount_expr()), 0).label("rub"))
        .where(Transaction.status == TransactionStatus.paid)
        .group_by(Transaction.user_id)
        .subquery()
    )
    result = await session.execute(
        select(
            User,
            ref1,
            ref2,
            ref3,
            func.coalesce(gens.c.count, 0),
            func.coalesce(revenue.c.rub, 0),
        )
        .outerjoin(ref1, ref1.id == User.referrer_id)
        .outerjoin(ref2, ref2.id == User.referrer_l2_id)
        .outerjoin(ref3, ref3.id == User.referrer_l3_id)
        .outerjoin(gens, gens.c.user_id == User.id)
        .outerjoin(revenue, revenue.c.user_id == User.id)
        .where(
            (User.referrer_id.is_not(None))
            | (User.referrer_l2_id.is_not(None))
            | (User.referrer_l3_id.is_not(None))
        )
        .order_by(desc(User.created_at))
        .limit(limit)
    )
    return [
        ReferralBindingView(
            user=user,
            referrer=referrer,
            referrer_l2=referrer_l2,
            referrer_l3=referrer_l3,
            generations_count=int(gens_count or 0),
            paid_rub=float(paid_rub or 0),
        )
        for user, referrer, referrer_l2, referrer_l3, gens_count, paid_rub in result.all()
    ]


async def ban_user(session: AsyncSession, tg_id: int | None) -> bool:
    if tg_id is None:
        return False
    result = await session.execute(
        update(User).where(User.tg_id == tg_id).values(is_banned=True).returning(User.id)
    )
    await session.commit()
    return result.scalar_one_or_none() is not None


async def unban_user(session: AsyncSession, tg_id: int | None) -> bool:
    if tg_id is None:
        return False
    result = await session.execute(
        update(User).where(User.tg_id == tg_id).values(is_banned=False).returning(User.id)
    )
    await session.commit()
    return result.scalar_one_or_none() is not None


async def set_user_banned_by_id(session: AsyncSession, user_id: int, *, banned: bool) -> bool:
    """Admin caller has already authorized the exact canonical account target."""
    if type(user_id) is not int or user_id <= 0 or type(banned) is not bool:
        return False
    result = await session.execute(
        update(User).where(User.id == user_id).values(is_banned=banned).returning(User.id)
    )
    await session.commit()
    return result.scalar_one_or_none() is not None


# ─── Generations ─────────────────────────────────────────────────────────────

async def create_generation(
    session: AsyncSession,
    user_id: int,
    model: str,
    gen_type: GenerationType,
    prompt: str,
    credits_spent: int,
    image_session_id: int | None = None,
    parent_generation_id: int | None = None,
    action_type: ImageGenerationAction | None = None,
    source_feed_gen_id: int | None = None,
    input_params: dict | list | str | None = None,
) -> Generation:
    if isinstance(input_params, (dict, list)):
        input_params_value = json.dumps(input_params, ensure_ascii=False)
    else:
        input_params_value = input_params
    gen = Generation(
        user_id=user_id,
        model=model,
        gen_type=gen_type,
        prompt=prompt,
        credits_spent=credits_spent,
        image_session_id=image_session_id,
        parent_generation_id=parent_generation_id,
        action_type=action_type,
        source_feed_gen_id=source_feed_gen_id,
        input_params=input_params_value,
        status=GenerationStatus.pending,
    )
    session.add(gen)
    await session.commit()
    await session.refresh(gen)
    await _publish_generation_update(gen)
    return gen


async def update_generation_task(
    session: AsyncSession, gen_id: int, task_id: str, *, expected_task_id: str | None = None
) -> bool:
    conditions = [
        Generation.id == gen_id,
        Generation.status.in_((GenerationStatus.pending, GenerationStatus.processing)),
    ]
    if expected_task_id == "":
        # Explicit unsubmitted CAS, also forwarded by repeat-runtime wrappers.
        conditions.append(or_(Generation.task_id.is_(None), Generation.task_id == ""))
    elif expected_task_id is not None:
        conditions.append(Generation.task_id == expected_task_id)
    result = await session.execute(
        update(Generation)
        .where(*conditions)
        .values(task_id=task_id, status=GenerationStatus.processing)
        .returning(Generation)
    )
    gen = result.scalar_one_or_none()
    await session.commit()
    if gen is not None:
        await _publish_generation_update(gen)
    return gen is not None


SEEDANCE_SUBMISSION_KEY = "neironych_submission"
SEEDANCE_SUBMISSION_PREFIXES = ("neironych-submit:", "web:neironych-submit:")


async def _locked_seedance_generation(session, gen_id):
    return (await session.execute(
        select(Generation).where(Generation.id == gen_id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


def _active_seedance_submission(gen, client_request_id):
    if (gen is None or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.gen_type != GenerationType.video):
        return None
    params = parse_input_params(gen.input_params)
    marker = params.get(SEEDANCE_SUBMISSION_KEY)
    if (not isinstance(marker, dict) or marker.get("client_request_id") != client_request_id
            or marker.get("product_model") != gen.model
            or marker.get("state") not in {"submitting", "submission_unknown"}
            or gen.task_id not in ("neironych-submit:" + client_request_id,
                                   "web:neironych-submit:" + client_request_id)):
        return None
    return params


async def _has_pending_refunded_seedance_review(
    session: AsyncSession, user_id: int,
) -> bool:
    """Report unresolved supplier reviews for support and finance workflows."""
    from core.seedance_reconciliation import PRODUCT_MODELS

    candidates = (await session.execute(
        select(Generation.input_params).where(
            Generation.user_id == user_id,
            Generation.status == GenerationStatus.failed,
            Generation.model.in_(tuple(PRODUCT_MODELS)),
            Generation.input_params.like("%seedance_refund_provider_review%"),
        )
    )).scalars().all()
    return any(
        isinstance(review := parse_input_params(raw).get(
            SEEDANCE_REFUND_PROVIDER_REVIEW_KEY
        ), dict) and review.get("state") in {
            "pending", "remote_completed_pending_finance", "needs_admin_resolution",
        }
        for raw in candidates
    )


KIE_VIDEO_CALLBACK_KEY = "kie_video_callback"
KIE_VIDEO_SUBMISSION_KEY = "kie_video_submission"


async def register_kie_video_callback(
    session: AsyncSession, gen_id: int, *, surface: str,
) -> bool:
    """Persist signed callback correlation before provider POST can occur."""
    gen = await _locked_seedance_generation(session, gen_id)
    if gen is None or gen.status not in (
        GenerationStatus.pending, GenerationStatus.processing
    ):
        await session.rollback()
        return False
    params = parse_input_params(gen.input_params)
    current = params.get(KIE_VIDEO_CALLBACK_KEY)
    if isinstance(current, dict) and current.get("generation_id") == gen_id:
        await session.rollback()
        return True
    params[KIE_VIDEO_CALLBACK_KEY] = {
        "generation_id": gen_id, "surface": surface,
        "registered_at": datetime.now(timezone.utc).isoformat(),
    }
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True


async def begin_kie_video_submission(
    session: AsyncSession, gen_id: int, client_request_id: str,
) -> bool:
    """Atomic single-use KIE purchase admission, even after primary rejection.

    The callback correlation is committed first. A fallback may replace only a
    Neironych journal whose exact attempt is still at the submitting marker;
    an ambiguous/accepted provider state must NEVER launch KIE.
    """
    from api.kling4_contract import KLING4_MODELS
    from core.seedance_reconciliation import PRODUCT_MODELS as SEEDANCE_MODELS
    PRODUCT_MODELS = SEEDANCE_MODELS | KLING4_MODELS

    gen = await _locked_seedance_generation(session, gen_id)
    if (
        gen is None or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
        or gen.gen_type != GenerationType.video or gen.model not in PRODUCT_MODELS
    ):
        await session.commit()
        return False
    params = parse_input_params(gen.input_params)
    callback = params.get(KIE_VIDEO_CALLBACK_KEY)
    if (
        not isinstance(callback, dict)
        or callback.get("generation_id") != gen_id
        or params.get(KIE_VIDEO_SUBMISSION_KEY)
    ):
        await session.commit()
        return False

    current_id = str(gen.task_id or "")
    neironych = params.get(SEEDANCE_SUBMISSION_KEY)
    if current_id:
        if (
            current_id not in (
                f"neironych-submit:{client_request_id}",
                f"web:neironych-submit:{client_request_id}",
            )
            or not isinstance(neironych, dict)
            or neironych.get("client_request_id") != client_request_id
            or neironych.get("product_model") != gen.model
            or neironych.get("state") != "submitting"
        ):
            await session.commit()
            return False
        neironych["state"] = "definite_rejected_fallback_kie"
    elif neironych:
        await session.commit()
        return False

    params[KIE_VIDEO_SUBMISSION_KEY] = {
        "state": "submitting",
        "correlation_id": gen_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "origin": "neironych_definite_rejection" if current_id else "kie_primary",
    }
    gen.task_id = ("web:" if callback.get("surface") == "web" else "") + f"kie-submit:{gen_id}"
    gen.status = GenerationStatus.processing
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def begin_neironych_fallback_after_kie_rejection(
    session: AsyncSession, gen_id: int, client_request_id: str,
    idempotency_key: str, payload_sha256: str, *,
    product_model: str, surface: str = "miniapp",
) -> bool:
    """Atomically transfer a definitely rejected KIE attempt to Neironych."""
    from core.seedance_reconciliation import PRODUCT_MODELS

    if str(uuid.UUID(client_request_id)) != client_request_id:
        raise ValueError("Invalid submission UUID")
    if product_model not in PRODUCT_MODELS or not idempotency_key:
        raise ValueError("Invalid submission identity")
    if len(payload_sha256) != 64 or any(
        char not in "0123456789abcdef" for char in payload_sha256
    ):
        raise ValueError("Invalid submission fingerprint")

    gen = await _locked_seedance_generation(session, gen_id)
    params = parse_input_params(gen.input_params) if gen is not None else {}
    callback = params.get(KIE_VIDEO_CALLBACK_KEY)
    kie = params.get(KIE_VIDEO_SUBMISSION_KEY)
    expected_task = ("web:" if surface == "web" else "") + f"kie-submit:{gen_id}"
    if (
        gen is None
        or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
        or gen.gen_type != GenerationType.video
        or gen.model != product_model
        or gen.task_id != expected_task
        or params.get(SEEDANCE_SUBMISSION_KEY)
        or not isinstance(callback, dict)
        or callback.get("generation_id") != gen_id
        or callback.get("surface") != surface
        or not isinstance(kie, dict)
        or kie.get("state") != "definite_rejected_neironych_pending"
        or kie.get("origin") != "kie_primary"
        or kie.get("correlation_id") != gen_id
    ):
        await session.commit()
        return False

    now = datetime.now(timezone.utc).isoformat()
    kie.update({
        "state": "definite_rejected_fallback_neironych",
        "fallback_started_at": now,
    })
    params[KIE_VIDEO_SUBMISSION_KEY] = kie
    params[SEEDANCE_SUBMISSION_KEY] = {
        "client_request_id": client_request_id,
        "idempotency_key": idempotency_key,
        "payload_sha256": payload_sha256,
        "product_model": product_model,
        "state": "submitting",
        "started_at": now,
        "origin": "kie_definite_rejection",
    }
    params[RECONCILIATION_KEY] = {"required": False}
    gen.task_id = (
        ("web:" if surface == "web" else "")
        + "neironych-submit:"
        + client_request_id
    )
    gen.status = GenerationStatus.processing
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def mark_kie_video_definite_rejection(
    session: AsyncSession, gen_id: int,
) -> bool:
    """Durably prove KIE accepted no task before any fallback preparation."""
    gen = await _locked_seedance_generation(session, gen_id)
    params = parse_input_params(gen.input_params) if gen is not None else {}
    callback = params.get(KIE_VIDEO_CALLBACK_KEY)
    kie = params.get(KIE_VIDEO_SUBMISSION_KEY)
    expected_task = (
        ("web:" if isinstance(callback, dict) and callback.get("surface") == "web" else "")
        + f"kie-submit:{gen_id}"
    )
    if (
        gen is None
        or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
        or gen.gen_type != GenerationType.video
        or gen.model not in {"wan/3-0-video", "wan/3-0-video-prime"}
        or gen.task_id != expected_task
        or not isinstance(callback, dict)
        or callback.get("generation_id") != gen_id
        or not isinstance(kie, dict)
        or kie.get("origin") != "kie_primary"
        or kie.get("correlation_id") != gen_id
    ):
        await session.commit()
        return False
    if kie.get("state") == "definite_rejected_neironych_pending":
        await session.commit()
        return True
    if kie.get("state") != "submitting":
        await session.commit()
        return False
    kie.update({
        "state": "definite_rejected_neironych_pending",
        "rejected_at": datetime.now(timezone.utc).isoformat(),
    })
    params[KIE_VIDEO_SUBMISSION_KEY] = kie
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def mark_kie_video_submission_unknown(
    session: AsyncSession, gen_id: int,
) -> bool:
    """Never refund a Kie createTask with unknown acceptance."""
    gen = await _locked_seedance_generation(session, gen_id)
    if gen is None or gen.status not in (
        GenerationStatus.pending, GenerationStatus.processing
    ):
        await session.rollback()
        return False
    params = parse_input_params(gen.input_params)
    info = params.get(KIE_VIDEO_CALLBACK_KEY)
    if not isinstance(info, dict) or info.get("generation_id") != gen_id:
        await session.rollback()
        return False
    current = str(gen.task_id or "")
    if current and not current.startswith((
        "neironych-submit:", "web:neironych-submit:",
        "kie-submit:", "web:kie-submit:",
    )):
        # A signed webhook already bound the task. Never overwrite it.
        await session.rollback()
        return False
    now = datetime.now(timezone.utc).isoformat()
    params[KIE_VIDEO_SUBMISSION_KEY] = {
        "state": "submission_unknown", "started_at": now,
        "correlation_id": gen_id,
    }
    prior = params.get(SEEDANCE_SUBMISSION_KEY)
    if isinstance(prior, dict) and prior.get("state") == "submitting":
        prior["state"] = "definite_rejected_fallback_kie"
    gen.task_id = ("web:" if info.get("surface") == "web" else "") + (
        f"kie-submit:{gen_id}"
    )
    gen.status = GenerationStatus.processing
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def bind_kie_video_callback(
    session: AsyncSession, gen_id: int, provider_task_id: str,
) -> Generation | None:
    """Bind only a server-signed Kie callback to its originally paid order."""
    from api.kling4_contract import KLING4_MODELS
    from core.seedance_reconciliation import PRODUCT_MODELS as SEEDANCE_MODELS
    PRODUCT_MODELS = SEEDANCE_MODELS | KLING4_MODELS

    task = str(provider_task_id or "").strip()
    if not task or len(task) > 180:
        return None
    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if gen is None or gen.gen_type != GenerationType.video or gen.model not in PRODUCT_MODELS:
        await session.rollback()
        return None
    params = parse_input_params(gen.input_params)
    callback = params.get(KIE_VIDEO_CALLBACK_KEY)
    if not isinstance(callback, dict) or callback.get("generation_id") != gen_id:
        await session.rollback()
        return None
    if gen.status in (GenerationStatus.done, GenerationStatus.failed):
        # rollback expires mapped columns even under expire_on_commit=False.
        # The webhook still needs to read the terminal row after returning.
        await session.commit()
        return gen
    kie_entry = params.get(KIE_VIDEO_SUBMISSION_KEY)
    if isinstance(kie_entry, dict) and kie_entry.get("state") in {
        "definite_rejected_neironych_pending",
        "definite_rejected_fallback_neironych",
    }:
        await session.rollback()
        return None
    current = str(gen.task_id or "")
    if current and not current.startswith((
        "neironych-submit:", "web:neironych-submit:",
        "kie-submit:", "web:kie-submit:",
    )):
        await session.rollback()
        return None
    bound = ("web:" if callback.get("surface") == "web" else "") + task
    gen.task_id = bound
    gen.status = GenerationStatus.processing
    entry = params.get(KIE_VIDEO_SUBMISSION_KEY)
    entry = entry if isinstance(entry, dict) else {}
    entry.update({"state": "bound", "provider_task_id": task})
    params[KIE_VIDEO_SUBMISSION_KEY] = entry
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return gen


async def record_late_kie_video_callback(
    session: AsyncSession, gen_id: int, provider_task_id: str, *, succeeded: bool,
) -> bool:
    """Ledger-neutral late Kie result, after the user's SLA refund committed."""
    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if gen is None or gen.status != GenerationStatus.failed:
        await session.rollback()
        return False
    params = parse_input_params(gen.input_params)
    review = params.get(SEEDANCE_REFUND_PROVIDER_REVIEW_KEY)
    if not isinstance(review, dict) or review.get("state") not in {
        "pending", "needs_admin_resolution",
    } or not str(review.get("original_task_id") or "").removeprefix("web:").startswith(
        "kie-submit:"
    ):
        await session.rollback()
        return False
    review["provider_task_id"] = str(provider_task_id)
    review["last_provider_status"] = "done" if succeeded else "failed"
    review["state"] = "remote_completed_pending_finance" if succeeded else "remote_failed"
    review["reconciled_at"] = datetime.now(timezone.utc).isoformat()
    params[SEEDANCE_REFUND_PROVIDER_REVIEW_KEY] = review
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True


async def record_late_image_provider_outcome(
    session: AsyncSession, gen_id: int, *, provider: str,
    provider_task_id: str | None, succeeded: bool,
) -> bool:
    """Record supplier work after an HTTP 5xx refund without changing the wallet."""
    row = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None or row.gen_type != GenerationType.image or row.status != GenerationStatus.failed:
        await session.rollback()
        return False
    params = parse_input_params(row.input_params)
    review = params.get(IMAGE_REFUND_PROVIDER_REVIEW_KEY)
    if (not isinstance(review, dict) or review.get("state") != "pending"
            or review.get("provider") != provider):
        await session.rollback()
        return False
    review["provider_task_id"] = str(provider_task_id or "")
    review["last_provider_status"] = "done" if succeeded else "failed"
    review["state"] = "remote_completed_pending_finance" if succeeded else "remote_failed"
    review["reconciled_at"] = datetime.now(timezone.utc).isoformat()
    params[IMAGE_REFUND_PROVIDER_REVIEW_KEY] = review
    row.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True


async def register_legacy_image_5xx_supplier_review(
    session: AsyncSession, gen_id: int, *, provider: str,
) -> bool:
    """Attach review metadata to an already-refunded pre-review 5xx task."""
    if provider not in {"neironych", "nexus"}:
        raise ValueError("Unsupported image provider")
    row = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None or row.gen_type != GenerationType.image or row.status != GenerationStatus.failed:
        await session.rollback()
        return False
    params = parse_input_params(row.input_params)
    if (params.get(IMAGE_REFUND_PROVIDER_REVIEW_KEY)
            or params.get("refund_applied") is not True
            or not str(params.get("refund_note") or "").startswith(
                f"image:http_5xx:{provider}"
            )):
        await session.rollback()
        return False
    params[IMAGE_REFUND_PROVIDER_REVIEW_KEY] = {
        "state": "pending", "provider": provider,
        "original_task_id": str(row.task_id or ""),
        "last_provider_status": "http_5xx",
        "refunded_at": (row.finished_at or datetime.now(timezone.utc)).isoformat(),
    }
    row.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True


async def resolve_refunded_image_provider_review(
    session: AsyncSession, gen_id: int, *, resolution: str,
    admin_tg_id: int, note: str,
) -> bool:
    """Operator-only supplier cost settlement; customer state and credits stay final."""
    if resolution not in {"confirmed_not_accepted", "cost_reconciled"}:
        raise ValueError("Invalid supplier reconciliation resolution")
    if not admin_tg_id or len(note.strip()) < 12:
        raise ValueError("Supplier review resolution requires an actor and evidence")
    row = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None or row.gen_type != GenerationType.image or row.status != GenerationStatus.failed:
        await session.rollback()
        return False
    params = parse_input_params(row.input_params)
    review = params.get(IMAGE_REFUND_PROVIDER_REVIEW_KEY)
    if not isinstance(review, dict) or review.get("state") not in {
        "pending", "remote_completed_pending_finance", "needs_admin_resolution",
    }:
        await session.rollback()
        return False
    review.update({
        "state": "settled", "resolution": resolution,
        "resolved_by_admin_tg_id": int(admin_tg_id),
        "resolved_at": datetime.now(timezone.utc).isoformat(),
        "resolution_note": note.strip(),
    })
    params[IMAGE_REFUND_PROVIDER_REVIEW_KEY] = review
    row.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True


async def resolve_refunded_seedance_provider_review(
    session: AsyncSession, gen_id: int, *,
    resolution: str, admin_tg_id: int, note: str,
) -> bool:
    """Operator-only vendor liability settlement; never touches user credits.

    Only the authenticated web admin route can call this. A valid explanation
    and actor are recorded durably with the original provider UUID and refund.
    """
    if resolution not in {"confirmed_not_accepted", "cost_reconciled"}:
        raise ValueError("Invalid supplier reconciliation resolution")
    if not admin_tg_id or len(note.strip()) < 12:
        raise ValueError("Supplier review resolution requires an actor and evidence")
    row = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None or row.status != GenerationStatus.failed:
        await session.rollback()
        return False
    params = parse_input_params(row.input_params)
    review = params.get(SEEDANCE_REFUND_PROVIDER_REVIEW_KEY)
    if (not isinstance(review, dict) or review.get("state") not in {
        "pending", "remote_completed_pending_finance", "needs_admin_resolution",
    }):
        await session.rollback()
        return False
    review["state"] = "settled"
    review["resolution"] = resolution
    review["resolved_by_admin_tg_id"] = int(admin_tg_id)
    review["resolved_at"] = datetime.now(timezone.utc).isoformat()
    review["resolution_note"] = note.strip()
    params[SEEDANCE_REFUND_PROVIDER_REVIEW_KEY] = review
    row.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True


async def begin_seedance_submission(
    session, gen_id: int, client_request_id: str, idempotency_key: str,
    payload_sha256: str, *, product_model: str, surface: str = "miniapp",
    expected_ready_task: str | None = None,
) -> bool:
    """Single-use durable launch record. No caller may POST unless this commits."""
    from core.seedance_reconciliation import PRODUCT_MODELS

    if str(uuid.UUID(client_request_id)) != client_request_id:
        raise ValueError("Invalid submission UUID")
    if product_model not in PRODUCT_MODELS or not idempotency_key:
        raise ValueError("Invalid submission identity")
    if len(payload_sha256) != 64 or any(c not in "0123456789abcdef" for c in payload_sha256):
        raise ValueError("Invalid submission fingerprint")
    if product_model == "happywan":
        if not expected_ready_task or not expected_ready_task.removeprefix("web:").startswith("happywan-ready:"):
            raise ValueError("HappyWan requires a durable queue marker")
        if expected_ready_task.startswith("web:") != (surface == "web"):
            raise ValueError("HappyWan surface does not match the queue marker")
    elif expected_ready_task is not None:
        raise ValueError("Unexpected launch marker")
    gen = await _locked_seedance_generation(session, gen_id)
    params = parse_input_params(gen.input_params) if gen is not None else {}
    if (gen is None or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.gen_type != GenerationType.video or gen.model != product_model
            or (gen.task_id or None) != expected_ready_task or params.get(SEEDANCE_SUBMISSION_KEY)):
        await session.commit()
        return False
    params[SEEDANCE_SUBMISSION_KEY] = {
        "client_request_id": client_request_id, "idempotency_key": idempotency_key,
        "payload_sha256": payload_sha256, "product_model": product_model,
        "state": "submitting", "started_at": datetime.now(timezone.utc).isoformat(),
    }
    params[RECONCILIATION_KEY] = {"required": False}
    gen.input_params = json.dumps(params, ensure_ascii=False)
    gen.task_id = ("web:" if surface == "web" else "") + "neironych-submit:" + client_request_id
    gen.status = GenerationStatus.processing
    await session.commit()
    return True


async def mark_seedance_submission_unknown(
    session, gen_id: int, client_request_id: str, *, reason: str = "submission_unknown",
) -> bool:
    """Keep credits held; CAS cannot turn a bound or terminal job into review."""
    gen = await _locked_seedance_generation(session, gen_id)
    params = _active_seedance_submission(gen, client_request_id)
    if params is None:
        await session.commit()
        return False
    params[SEEDANCE_SUBMISSION_KEY]["state"] = "submission_unknown"
    params[RECONCILIATION_KEY] = {
        "required": True, "reason": "submission_outcome_unknown",
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }
    if gen.task_id.startswith("neironych-submit:") and NEIRONYCH_VIDEO_NOTICE_KEY not in params:
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = await _new_video_notice_for_user(session, gen.user_id, "reconciliation")
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def bind_seedance_submission_task(session, gen_id: int, client_request_id: str, task_id: str) -> bool:
    """Bind exactly once; accept a definite-rejection fallback ID as well."""
    if not task_id or task_id.startswith(SEEDANCE_SUBMISSION_PREFIXES):
        raise ValueError("A real provider task is required")
    gen = await _locked_seedance_generation(session, gen_id)
    params = _active_seedance_submission(gen, client_request_id)
    if params is None:
        await session.commit()
        return False
    if gen.task_id.startswith("web:") and not task_id.startswith("web:"):
        task_id = "web:" + task_id
    params[SEEDANCE_SUBMISSION_KEY]["state"] = "bound"
    params[RECONCILIATION_KEY] = {"required": False}
    notice = params.get(NEIRONYCH_VIDEO_NOTICE_KEY)
    if isinstance(notice, dict) and notice.get("kind") == "reconciliation":
        params.pop(NEIRONYCH_VIDEO_NOTICE_KEY)
    gen.input_params = json.dumps(params, ensure_ascii=False)
    gen.task_id = task_id
    gen.status = GenerationStatus.processing
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def persist_nexus_image_submission(
    session: AsyncSession, gen_id: int, task_id: str, snapshot: dict
) -> bool:
    """Commit immutable launch evidence once, before making any paid request.

    Even concurrent callers with the same UUID cannot both submit: the second
    sees the existing snapshot under a row lock and must not issue a POST.
    """
    result = await session.execute(
        select(Generation).where(Generation.id == gen_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    gen = result.scalar_one_or_none()
    if not gen or gen.status not in (GenerationStatus.pending, GenerationStatus.processing):
        await session.commit()
        return False
    params = parse_input_params(gen.input_params)
    if params.get("nexus_submission"):
        await session.commit()
        return False
    params["nexus_submission"] = snapshot
    gen.input_params = json.dumps(params, ensure_ascii=False)
    gen.task_id = task_id
    gen.status = GenerationStatus.processing
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def finish_generation(
    session: AsyncSession,
    gen_id: int,
    result_url: str,
    result_urls: list[str] | None = None,
    *,
    expected_task_id: str | None = None,
    queue_neironych_video_notice: bool = False,
    happywan_billed_seconds: object = None,
) -> Generation | None:
    original_urls = [url for url in (result_urls or [result_url]) if url]
    clean_urls: list[str] = []
    for url in original_urls:
        mirrored = await mirror_url(url)
        if mirrored:
            clean_urls.append(mirrored)
    if not clean_urls:
        clean_urls = original_urls
    result_url = clean_urls[0] if clean_urls else result_url
    conditions = [
        Generation.id == gen_id,
        Generation.status.in_((GenerationStatus.pending, GenerationStatus.processing)),
    ]
    if expected_task_id is not None:
        conditions.append(Generation.task_id == expected_task_id)

    # One lock serializes final delivery with failure refunds and parallel
    # poll/webhook completions. WAN edit's duration refund, credit ledger,
    # settled marker, and done/notice transition must share this transaction.
    locked = (await session.execute(
        select(Generation).where(*conditions).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if (locked is None
            or locked.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or (expected_task_id is not None and locked.task_id != expected_task_id)):
        await session.commit()
        return None

    fields: dict[str, object] = {
        "status": GenerationStatus.done,
        "result_url": result_url,
        "result_urls": json.dumps(clean_urls, ensure_ascii=False),
        "finished_at": datetime.now(timezone.utc),
    }
    params = parse_input_params(locked.input_params)
    if getattr(locked, "model", None) == "happywan":
        from core.happywan_billing import HappyWanBillingError, HappyWanReserve, settle_reserve

        bill = params.get("happywan_billing")
        if not isinstance(bill, dict) or bill.get("settled") is not False:
            raise HappyWanBillingError("HappyWan reserve is missing or already settled")
        try:
            reserve = HappyWanReserve(
                Decimal(bill["rate"]), Decimal(bill["reserved_seconds"]), Decimal(bill["reserved_credits"]),
            )
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise HappyWanBillingError("HappyWan reserve is invalid") from exc
        if (
            not all(item.is_finite() and item > 0 for item in (reserve.rate, reserve.billed_seconds, reserve.credits))
            or reserve.credits != Decimal(str(locked.credits_spent))
        ):
            raise HappyWanBillingError("HappyWan reserve does not match wallet")
        final = settle_reserve(reserve, provider_billed_seconds=happywan_billed_seconds)
        if final.refund_credits:
            amount = float(final.refund_credits)
            balance = await session.scalar(
                update(User).where(User.id == locked.user_id)
                .values(credits=User.credits + amount).returning(User.credits),
            )
            if balance is None:
                raise RuntimeError("HappyWan settlement user is missing")
            await _insert_credit_ledger(
                session, user_id=locked.user_id, delta=amount, balance_after=float(balance),
                entry_type="happywan_duration_refund", source_type="generation",
                source_id=str(gen_id), note="verified_neironych_usage",
            )
        params["happywan_billing"] = {
            **bill, "settled": True, "actual_billed_seconds": str(final.billed_seconds),
            "final_credits": str(final.final_credits), "refunded_credits": str(final.refund_credits),
        }
        fields["credits_spent"] = float(final.final_credits)
        fields["input_params"] = json.dumps(params, ensure_ascii=False)
    wan_billing = params.get("wan30_billing")
    if (getattr(locked, "model", None) in {"wan/3-0-video", "wan/3-0-video-prime"}
            and isinstance(wan_billing, dict)
            and wan_billing.get("settled") is False):
        from api.wan30_settlement import (
            calculate_wan30_settlement,
            probe_wan30_output_seconds,
        )

        actual_seconds = await probe_wan30_output_seconds(result_url)
        settled = calculate_wan30_settlement(
            wan_billing, output_seconds=actual_seconds,
            credits_spent=float(locked.credits_spent or 0),
        )
        if settled.overage_seconds:
            # Never charge more than the customer explicitly approved.
            logger.error(
                "WAN duration exceeded customer reserve gen=%s overage_seconds=%s",
                gen_id, settled.overage_seconds,
            )
        if settled.refund_credits:
            balance_result = await session.execute(
                update(User)
                .where(User.id == locked.user_id)
                .values(credits=User.credits + settled.refund_credits)
                .returning(User.credits)
            )
            balance_after = balance_result.scalar_one_or_none()
            if balance_after is None:
                raise RuntimeError("WAN settlement user is missing")
            await _insert_credit_ledger(
                session,
                user_id=locked.user_id,
                delta=settled.refund_credits,
                balance_after=float(balance_after),
                entry_type="wan30_duration_refund",
                source_type="generation",
                source_id=str(gen_id),
                note="wan30:verified_output_duration",
            )
        params["wan30_billing"] = {
            **wan_billing,
            "settled": True,
            "actual_output_seconds": settled.output_seconds,
            "actual_output_billable_seconds": settled.output_billable_seconds,
            "final_billable_seconds": settled.billable_seconds,
            "final_credits": settled.final_credits,
            "refunded_credits": settled.refund_credits,
            "overage_seconds": settled.overage_seconds,
        }
        fields["credits_spent"] = settled.final_credits
        if wan_billing.get("prompt_reward_deferred") is True:
            from db.prompt_repository import apply_deferred_prompt_rewards

            royalties = await apply_deferred_prompt_rewards(
                session,
                prompt_id=params.get("prompt_id"),
                using_user_id=locked.user_id,
                final_credits=settled.final_credits,
                generation_id=gen_id,
            )
            params["wan30_billing"]["prompt_rewards_settled"] = True
            params["wan30_billing"]["prompt_rewards"] = royalties
        logger.info(
            "WAN duration settled gen=%s billable_seconds=%s refund_credits=%s overage_seconds=%s",
            gen_id, settled.billable_seconds, settled.refund_credits, settled.overage_seconds,
        )
    if queue_neironych_video_notice:
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = await _new_video_notice_for_user(session, locked.user_id, "done")
    if queue_neironych_video_notice or (
            isinstance(wan_billing, dict) and wan_billing.get("settled") is False):
        fields["input_params"] = json.dumps(params, ensure_ascii=False)

    result = await session.execute(
        update(Generation).where(*conditions).values(**fields).returning(Generation)
    )
    gen = result.scalar_one_or_none()
    await session.commit()

    # Already finalized elsewhere; do not double-credit royalties.
    if not gen:
        return None

    await _publish_generation_update(gen)

    # Pay a fixed reward to the author of the source feed post (if remixed from feed).

    if not gen.source_feed_gen_id:
        return gen

    source = await get_generation_by_id(session, gen.source_feed_gen_id)
    if not source:
        logger.info(
            "Feed remix royalty skipped: reason=source_generation_not_found source_generation=%s generation=%s remixer=%s credits_spent=%s",
            gen.source_feed_gen_id,
            gen.id,
            gen.user_id,
            gen.credits_spent,
        )
        return gen

    if source.user_id == gen.user_id:
        logger.info(
            "Feed remix royalty skipped: reason=self_remix source_user=%s remixer=%s source_generation=%s generation=%s credits_spent=%s",
            source.user_id,
            gen.user_id,
            source.id,
            gen.id,
            gen.credits_spent,
        )
        return gen

    if gen.credits_spent <= 0:
        logger.info(
            "Feed remix royalty skipped: reason=non_positive_credits source_user=%s remixer=%s source_generation=%s generation=%s credits_spent=%s",
            source.user_id,
            gen.user_id,
            source.id,
            gen.id,
            gen.credits_spent,
        )
        return gen

    amount_rub = await credit_feed_remix_payout(
        session,
        generation=gen,
        source_generation=source,
    )
    if amount_rub <= 0:
        logger.info(
            "Feed remix royalty skipped: reason=zero_or_duplicate_rub_payout source_user=%s remixer=%s source_generation=%s generation=%s credits_spent=%s",
            source.user_id,
            gen.user_id,
            source.id,
            gen.id,
            gen.credits_spent,
        )
        return gen

    logger.info(
        "Feed remix royalty credited: source_user=%s remixer=%s credits_spent=%s amount_rub=%s source_generation=%s generation=%s",
        source.user_id,
        gen.user_id,
        gen.credits_spent,
        amount_rub,
        source.id,
        gen.id,
    )
    return gen


async def fail_generation(
    session: AsyncSession, gen_id: int, error: str
) -> bool:
    result = await session.execute(
        update(Generation)
        .where(
            Generation.id == gen_id,
            Generation.status.in_((GenerationStatus.pending, GenerationStatus.processing)),
        )
        .values(
            status=GenerationStatus.failed,
            error_msg=error,
            finished_at=datetime.now(timezone.utc),
        )
        .returning(Generation)
    )
    gen = result.scalar_one_or_none()
    updated = gen is not None
    await session.commit()
    await _publish_generation_update(gen)
    return updated


async def fail_generation_and_refund(
    session: AsyncSession,
    gen_id: int,
    error: str,
    *,
    entry_type: str = "generation_refund",
    refund_note: str | None = None,
    expected_task_id: str | None = None,
    require_missing_task_id: bool = False,
    recovery_task_id: str | None = None,
    video_notice_kind: str | None = None,
    provider_review: dict[str, object] | None = None,
    provider_review_key: str = SEEDANCE_REFUND_PROVIDER_REVIEW_KEY,
) -> tuple[bool, float]:
    """Fail a pending/processing generation and return its credits in one commit.

    Only the first caller wins the ``pending/processing -> failed`` transition,
    so a retried provider callback or a parallel reconcile poll cannot refund
    twice. The refund marker is merged into ``input_params`` and the ledger row
    references the generation, so a refund can be verified from either side.

    Returns ``(failed, refunded_credits)``. ``failed`` is False when the
    generation is missing or already final; ``refunded_credits`` is 0 when the
    transition lost the race or when nothing was charged.
    """
    result = await session.execute(
        select(Generation)
        .where(Generation.id == gen_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    generation = result.scalar_one_or_none()
    if generation is None:
        return False, 0.0
    if expected_task_id is not None and generation.task_id != expected_task_id:
        await session.commit()
        return False, 0.0
    if require_missing_task_id:
        current_params = parse_input_params(generation.input_params)
        callback = current_params.get(KIE_VIDEO_CALLBACK_KEY)
        if (generation.task_id not in (None, "")
                or isinstance(current_params.get(SEEDANCE_SUBMISSION_KEY), dict)
                or isinstance(current_params.get(KIE_VIDEO_SUBMISSION_KEY), dict)
                or (recovery_task_id is None and isinstance(callback, dict))):
            await session.commit()
            return False, 0.0
        if recovery_task_id is not None:
            expected_recovery_id = (
                ("web:" if isinstance(callback, dict) and callback.get("surface") == "web" else "")
                + f"kie-submit:{gen_id}"
            )
            if (not isinstance(callback, dict)
                    or callback.get("generation_id") != gen_id
                    or recovery_task_id != expected_recovery_id):
                await session.commit()
                return False, 0.0
    elif recovery_task_id is not None:
        raise ValueError("recovery_task_id requires a missing-ID guard")
    status = getattr(generation.status, "value", generation.status)
    if status not in (GenerationStatus.pending.value, GenerationStatus.processing.value):
        return False, 0.0

    credits = float(generation.credits_spent or 0.0)
    params = parse_input_params(generation.input_params)
    if recovery_task_id is not None:
        generation.task_id = recovery_task_id
    params["refund_applied"] = credits > 0
    if refund_note:
        params["refund_note"] = refund_note[:160]
    if video_notice_kind:
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = await _new_video_notice_for_user(session, generation.user_id, video_notice_kind)
    if provider_review:
        # Durable supplier review is committed with the user ledger transition.
        if provider_review_key not in {
            SEEDANCE_REFUND_PROVIDER_REVIEW_KEY, IMAGE_REFUND_PROVIDER_REVIEW_KEY,
        }:
            raise ValueError("Unsupported provider review key")
        params[provider_review_key] = dict(provider_review)
    generation.input_params = json.dumps(params, ensure_ascii=False)
    generation.status = GenerationStatus.failed
    generation.error_msg = error
    generation.finished_at = datetime.now(timezone.utc)
    await session.flush()

    refunded = 0.0
    if credits > 0:
        balance_result = await session.execute(
            update(User)
            .where(User.id == generation.user_id)
            .values(credits=User.credits + credits)
            .returning(User.credits)
        )
        balance_after = balance_result.scalar_one_or_none()
        if balance_after is not None:
            await _insert_credit_ledger(
                session,
                user_id=generation.user_id,
                delta=credits,
                balance_after=balance_after,
                entry_type=entry_type,
                source_type="generation",
                source_id=str(gen_id),
                note=refund_note,
            )
            refunded = credits

    await session.commit()
    logger.info(
        "Generation failed with refund: gen=%s user=%s refunded=%s entry_type=%s note=%s",
        gen_id,
        generation.user_id,
        refunded,
        entry_type,
        refund_note or "-",
    )
    await _publish_generation_update(generation)
    return True, refunded



@dataclass(frozen=True)
class NeironychVideoNoticeClaim:
    generation: Generation
    kind: str
    token: str
    attempt: int


def _notice_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def mark_neironych_video_reconciliation(
    session: AsyncSession, gen_id: int, *, expected_task_id: str,
) -> bool:
    """Persist internal provider uncertainty, silently and with no credit change."""
    generation = (await session.execute(
        select(Generation).where(Generation.id == gen_id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if (
        generation is None
        or generation.status not in {GenerationStatus.pending, GenerationStatus.processing}
        or generation.gen_type != GenerationType.video
        or generation.task_id != expected_task_id
        or not expected_task_id.startswith(("neironych:", "web:neironych:"))
    ):
        await session.commit()
        return False
    params = parse_input_params(generation.input_params)
    existing = params.get(RECONCILIATION_KEY)
    if isinstance(existing, dict) and existing.get("required") is True:
        await session.commit()
        return False
    params[RECONCILIATION_KEY] = {
        "required": True,
        "reason": "submission_outcome_unknown",
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }
    if expected_task_id.startswith("neironych:"):
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = await _new_video_notice_for_user(session, generation.user_id, "reconciliation")
    generation.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(generation)
    logger.warning("Neironych video requires manual reconciliation gen=%s task=%s", gen_id, expected_task_id)
    return True


async def current_neironych_review_notice(
    session: AsyncSession, gen_id: int, token: str, *, expected_task_id: str,
) -> Generation | None:
    """Fresh token/status check immediately before a nonterminal user notice."""
    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if gen is None:
        await session.commit()
        return None
    data = parse_input_params(gen.input_params).get(NEIRONYCH_VIDEO_NOTICE_KEY)
    valid = (
        gen.status in {GenerationStatus.pending, GenerationStatus.processing}
        and gen.gen_type == GenerationType.video
        and gen.task_id == expected_task_id
        and isinstance(data, dict)
        and data.get("kind") == "reconciliation"
        and data.get("state") == "sending"
        and data.get("token") == token
    )
    # Release the read transaction before network IO. Terminal commits after
    # this point remain protected from an obsolete acknowledgement by token.
    await session.commit()
    return gen if valid else None


def _suppress_neironych_review_notice(data: dict) -> None:
    data["state"] = "suppressed"
    data["suppressed_at"] = datetime.now(timezone.utc).isoformat()
    for key in ("token", "claimed_at", "retry_at"):
        data.pop(key, None)


async def suppress_claimed_neironych_review_notice(
    session: AsyncSession, gen_id: int, claim_token: str,
) -> bool:
    """Silence an already claimed review without clobbering a terminal notice."""
    generation = (await session.execute(
        select(Generation).where(Generation.id == gen_id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if generation is None:
        await session.commit()
        return False
    params = parse_input_params(generation.input_params)
    data = params.get(NEIRONYCH_VIDEO_NOTICE_KEY)
    if (not isinstance(data, dict) or data.get("kind") != "reconciliation"
            or data.get("state") != "sending" or data.get("token") != claim_token):
        await session.commit()
        return False
    _suppress_neironych_review_notice(data)
    params[NEIRONYCH_VIDEO_NOTICE_KEY] = data
    generation.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    logger.info("Claimed intermediate video notice suppressed gen=%s", gen_id)
    return True


async def claim_neironych_video_notice(
    session: AsyncSession, gen_id: int,
    *, lease_seconds: int | None = None, expected_kind: str | None = None,
) -> NeironychVideoNoticeClaim | None:
    """Atomic Telegram notice lease. Only one worker may send at a time."""
    generation = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if generation is None:
        await session.commit()
        return None

    params = parse_input_params(generation.input_params)
    data = params.get(NEIRONYCH_VIDEO_NOTICE_KEY)
    if not isinstance(data, dict):
        await session.commit()
        return None

    status = getattr(generation.status, "value", generation.status)
    kind = data.get("kind")
    state = data.get("state")
    task_identity = str(generation.task_id or "")
    kie_marker = params.get(KIE_VIDEO_SUBMISSION_KEY)
    confirmed_bound_kie = (
        getattr(generation, "model", None) in {"wan/3-0-video", "wan/3-0-video-prime", *KLING4_MODELS}
        and isinstance(kie_marker, dict)
        and kie_marker.get("state") == "bound"
        and bool(task_identity)
        and not task_identity.startswith("web:")
        and kie_marker.get("provider_task_id") == task_identity
    )
    known_provider_task = (
        task_identity.startswith(("neironych:", "neironych-submit:", "kie-submit:"))
        or confirmed_bound_kie
    )
    refunded_without_identity = (
        kind == "failed" and status == "failed"
        and generation.task_id in (None, "")
        and params.get("refund_applied") is True
    )
    if (
        kind not in {"done", "failed", "reconciliation"}
        or (expected_kind is not None and kind != expected_kind)
        or not (kind == status or (kind == "reconciliation" and status in {"pending", "processing"}))
        or generation.gen_type != GenerationType.video
        or state not in {"pending", "sending"}
    ):
        await session.commit()
        return None

    if await _video_notice_recipient_id(session, generation.user_id) is None:
        # Legacy queued or stale sending records may predate the owner guard.
        # No attempt increment, no fake sent acknowledgement, no future retries.
        _mark_video_notice_not_applicable(data)
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = data
        generation.input_params = json.dumps(params, ensure_ascii=False)
        await session.commit()
        return None

    if not (known_provider_task or refunded_without_identity):
        await session.commit()
        return None

    if kind == "reconciliation":
        # Retire legacy pending/sending review notices under the same lock as
        # terminal transitions. No Telegram call or attempt increment occurs.
        _suppress_neironych_review_notice(data)
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = data
        generation.input_params = json.dumps(params, ensure_ascii=False)
        await session.commit()
        logger.info("Neironych intermediate video notice suppressed gen=%s", gen_id)
        return None

    now = datetime.now(timezone.utc)
    if state == "pending":
        next_try = _notice_timestamp(data.get("retry_at"))
        if next_try and next_try > now:
            await session.commit()
            return None
    if state == "sending":
        claimed = _notice_timestamp(data.get("claimed_at"))
        lease = int(lease_seconds or settings.NEIRONYCH_VIDEO_NOTICE_LEASE_SECONDS)
        if claimed and now - claimed < timedelta(seconds=lease):
            await session.commit()
            return None

    # Crash after Telegram send but before acknowledgement can leave a
    # stale "sending" lease. Enforce the budget at *claim* time as well as at
    # completion, otherwise every restart can silently exceed max_attempts.
    current_attempts = max(0, int(data.get("attempts", 0) or 0))
    if current_attempts >= settings.NEIRONYCH_VIDEO_NOTICE_MAX_ATTEMPTS:
        data.update({"state": "dead_letter", "failed_at": now.isoformat()})
        for stale_key in ("token", "claimed_at", "retry_at"):
            data.pop(stale_key, None)
        params[NEIRONYCH_VIDEO_NOTICE_KEY] = data
        generation.input_params = json.dumps(params, ensure_ascii=False)
        await session.commit()
        logger.error(
            "Neironych video Telegram notice exhausted after crash gen=%s attempts=%s",
            gen_id, current_attempts,
        )
        return None

    token = str(uuid.uuid4())
    attempts = current_attempts + 1
    data.update({
        "state": "sending", "token": token, "attempts": attempts,
        "claimed_at": now.isoformat(),
    })
    data.pop("retry_at", None)
    params[NEIRONYCH_VIDEO_NOTICE_KEY] = data
    generation.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return NeironychVideoNoticeClaim(generation, str(kind), token, attempts)


async def complete_neironych_video_notice(
    session: AsyncSession, gen_id: int, claim_token: str, *,
    delivered: bool,
) -> bool:
    """Record a successful send or schedule a retry, without overriding a newer claim."""
    generation = (await session.execute(
        select(Generation).where(Generation.id == gen_id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if generation is None:
        await session.commit()
        return False
    params = parse_input_params(generation.input_params)
    data = params.get(NEIRONYCH_VIDEO_NOTICE_KEY)
    if not isinstance(data, dict) or data.get("state") != "sending" or data.get("token") != claim_token:
        await session.commit()
        return False

    now = datetime.now(timezone.utc)
    data.pop("token", None)
    data.pop("claimed_at", None)
    if delivered:
        data["state"] = "sent"
        data["sent_at"] = now.isoformat()
        data.pop("retry_at", None)
    elif await _video_notice_recipient_id(session, generation.user_id) is None:
        # A recipient may become ineligible after claim. The matching token
        # still fences the acknowledgment; actual successful send is preserved.
        _mark_video_notice_not_applicable(data)
    else:
        attempts = max(int(data.get("attempts", 1) or 1), 1)
        if attempts >= settings.NEIRONYCH_VIDEO_NOTICE_MAX_ATTEMPTS:
            # Permanently blocked/deleted chats must not cause unbounded
            # requests. Keep an operator-visible dead-letter record, with no
            # further automatic Telegram sends.
            data["state"] = "dead_letter"
            data["failed_at"] = now.isoformat()
            data.pop("retry_at", None)
            logger.error(
                "Neironych video Telegram notification dead-letter gen=%s attempts=%s",
                gen_id, attempts,
            )
        else:
            backoff = min(
                settings.NEIRONYCH_VIDEO_NOTICE_MAX_BACKOFF_SECONDS,
                settings.NEIRONYCH_VIDEO_NOTICE_RETRY_SECONDS * (2 ** min(attempts - 1, 16)),
            )
            data["state"] = "pending"
            data["retry_at"] = (now + timedelta(seconds=backoff)).isoformat()
    params[NEIRONYCH_VIDEO_NOTICE_KEY] = data
    generation.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    return True

async def get_generation_by_id(session: AsyncSession, gen_id: int) -> Generation | None:
    result = await session.execute(select(Generation).where(Generation.id == gen_id))
    return result.scalar_one_or_none()


async def get_generation_by_task_id(session: AsyncSession, task_id: str) -> Generation | None:
    result = await session.execute(select(Generation).where(Generation.task_id == task_id))
    return result.scalar_one_or_none()


# ─── Suno voices ─────────────────────────────────────────────────────────────

async def create_suno_voice(
    session: AsyncSession,
    *,
    user_id: int,
    name: str,
    source_audio_url: str,
    validate_task_id: str,
    language: str = "en",
    vocal_start_s: float = 0.0,
    vocal_end_s: float = 10.0,
    description: str | None = None,
    style: str | None = None,
    singer_skill_level: str | None = None,
) -> SunoVoice:
    voice = SunoVoice(
        user_id=user_id,
        name=name,
        description=description,
        style=style,
        source_audio_url=source_audio_url,
        validate_task_id=validate_task_id,
        language=language,
        vocal_start_s=vocal_start_s,
        vocal_end_s=vocal_end_s,
        singer_skill_level=singer_skill_level,
        status="validating",
    )
    session.add(voice)
    await session.commit()
    await session.refresh(voice)
    return voice


async def list_suno_voices(session: AsyncSession, user_id: int) -> list[SunoVoice]:
    result = await session.execute(
        select(SunoVoice)
        .where(SunoVoice.user_id == user_id)
        .order_by(SunoVoice.created_at.desc(), SunoVoice.id.desc())
    )
    return list(result.scalars().all())


async def get_suno_voice(session: AsyncSession, user_id: int, voice_id: int) -> SunoVoice | None:
    result = await session.execute(
        select(SunoVoice).where(SunoVoice.id == voice_id, SunoVoice.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def get_suno_voice_by_validate_task_id(
    session: AsyncSession,
    validate_task_id: str,
) -> SunoVoice | None:
    result = await session.execute(
        select(SunoVoice).where(SunoVoice.validate_task_id == validate_task_id)
    )
    return result.scalar_one_or_none()


async def get_suno_voice_by_voice_task_id(
    session: AsyncSession,
    voice_task_id: str,
) -> SunoVoice | None:
    result = await session.execute(select(SunoVoice).where(SunoVoice.voice_task_id == voice_task_id))
    return result.scalar_one_or_none()


async def update_suno_voice(
    session: AsyncSession,
    voice_id: int,
    **values,
) -> SunoVoice | None:
    allowed = {
        "name",
        "description",
        "style",
        "source_audio_url",
        "verify_audio_url",
        "validate_task_id",
        "voice_task_id",
        "voice_id",
        "validate_phrase",
        "language",
        "vocal_start_s",
        "vocal_end_s",
        "singer_skill_level",
        "status",
        "error_msg",
    }
    clean_values = {key: value for key, value in values.items() if key in allowed}
    clean_values["updated_at"] = datetime.now(timezone.utc)
    result = await session.execute(
        update(SunoVoice)
        .where(SunoVoice.id == voice_id)
        .values(**clean_values)
        .returning(SunoVoice)
    )
    voice = result.scalar_one_or_none()
    await session.commit()
    return voice


def _feed_remix_counts_stmt(generation_ids: list[int] | None = None):
    # Feed attribution survives successive edits in source_feed_gen_id.
    # parent_generation_id is the technical lineage, used only by legacy rows.
    source_id = func.coalesce(Generation.source_feed_gen_id, Generation.parent_generation_id)
    statement = (
        select(source_id.label("source_id"), func.count(Generation.id).label("remix_count"))
        .where(source_id.is_not(None), Generation.status == GenerationStatus.done)
        .group_by(source_id)
    )
    if generation_ids is not None:
        statement = statement.where(source_id.in_(generation_ids))
    return statement


async def get_public_generation_remix_counts(
    session: AsyncSession,
    generations: list[Generation],
) -> dict[int, int]:
    """Read counts for already-authorized published tasks in one bounded batch.

    An absent key means the task has no applicable public counter. A present
    zero is a measured empty count, not a fallback for an unavailable value.
    """
    generation_ids = sorted({
        int(generation.id)
        for generation in generations
        if getattr(generation, "is_public_feed", False)
        and getattr(generation, "gen_type", None) in (GenerationType.image, GenerationType.video)
    })
    if not generation_ids:
        return {}
    result = await session.execute(_feed_remix_counts_stmt(generation_ids))
    counts = dict.fromkeys(generation_ids, 0)
    counts.update({int(source_id): int(count) for source_id, count in result.all()})
    return counts


def _feed_score(gen: Generation, remix_count: int) -> float:
    generation_count = 1 + remix_count
    score = (
        gen.likes_count * 1
        + remix_count * 3
        + gen.shares_count * 5
        + generation_count * 4
    )
    created_at = gen.created_at
    if created_at and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    if created_at and (datetime.now(timezone.utc) - created_at).total_seconds() <= 2 * 60 * 60:
        score *= 1.5
    return float(score)


async def _feed_cards_from_stmt(
    session: AsyncSession,
    stmt,
    *,
    require_media: bool = True,
    sort_by_score: bool = True,
) -> list[FeedGenerationCard]:
    remix_counts = _feed_remix_counts_stmt().subquery()

    result = await session.execute(
        stmt.outerjoin(User, Generation.user_id == User.id)
        .outerjoin(ImageSession, Generation.image_session_id == ImageSession.id)
        .outerjoin(remix_counts, remix_counts.c.source_id == Generation.id)
        .add_columns(
            User.username,
            User.full_name,
            User.photo_url,
            ImageSession.aspect_ratio,
            ImageSession.quality,
            ImageSession.count,
            ImageSession.reference_url,
            ImageSession.reference_urls,
            func.coalesce(remix_counts.c.remix_count, 0).label("remix_count"),
        )
    )
    cards: list[FeedGenerationCard] = []
    for gen, username, full_name, author_photo_url, aspect_ratio, quality, count, reference_url, reference_urls, remix_count in result.all():
        if require_media and not _feed_media_url_is_available(gen.result_url):
            continue
        remix_total = int(remix_count or 0)
        cards.append(
            FeedGenerationCard(
                generation=gen,
                username=username,
                full_name=full_name,
                author_photo_url=author_photo_url,
                aspect_ratio=aspect_ratio,
                quality=quality,
                count=count,
                reference_url=reference_url,
                reference_urls=reference_urls,
                remix_count=remix_total,
                score=_feed_score(gen, remix_total),
            )
        )
    if sort_by_score:
        cards.sort(
            key=lambda card: (
                card.score,
                card.generation.created_at or datetime.min.replace(tzinfo=timezone.utc),
                card.generation.id,
            ),
            reverse=True,
        )
    return cards


async def get_feed_generations(
    session: AsyncSession,
    *,
    limit: int = 100,
) -> list[FeedGenerationCard]:
    """Return the public feed in deterministic newest-first order.

    The default feed is intentionally not relevance-ranked: once a publication
    is visible in the recent feed, engagement changes on other posts must not
    make it disappear while a user is scrolling.
    """
    stmt = (
        select(Generation)
        .where(
            Generation.gen_type.in_((GenerationType.image, GenerationType.video)),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            Generation.is_public_feed.is_(True),
        )
        .order_by(desc(Generation.created_at), desc(Generation.id))
        .limit(max(limit, 1) * 3)
    )
    cards = await _feed_cards_from_stmt(session, stmt, sort_by_score=False)
    return cards[:limit]


async def get_top_generations(
    session: AsyncSession,
    *,
    limit: int = 100,
) -> list[FeedGenerationCard]:
    """Return relevance-ranked public works for the explicit Top view."""
    stmt = (
        select(Generation)
        .where(
            Generation.gen_type.in_((GenerationType.image, GenerationType.video)),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            Generation.is_public_feed.is_(True),
        )
        .order_by(desc(Generation.created_at), desc(Generation.id))
        .limit(max(limit, 1) * 3)
    )
    cards = await _feed_cards_from_stmt(session, stmt, sort_by_score=True)
    return cards[:limit]


async def get_user_feed_generations(
    session: AsyncSession,
    user_id: int,
    *,
    limit: int = 200,
    offset: int = 0,
) -> list[FeedGenerationCard]:
    """Return the user's own public works in deterministic newest-first order.

    Bounded window (see /me/feed docstring): offset paging is supported, but
    callers should stay within the documented cap — deep offsets re-scan and
    re-join the user's public rows.
    """
    stmt = (
        select(Generation)
        .where(
            Generation.user_id == user_id,
            Generation.gen_type.in_((GenerationType.image, GenerationType.video)),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            Generation.is_public_feed.is_(True),
        )
        .order_by(desc(Generation.created_at), desc(Generation.id))
        .offset(max(offset, 0))
        .limit(max(limit, 1) * 3)
    )
    cards = await _feed_cards_from_stmt(session, stmt, sort_by_score=False)
    return cards[:limit]


async def get_top_day_generations(
    session: AsyncSession,
    *,
    limit: int = 10,
) -> list[FeedGenerationCard]:
    today = datetime.now(timezone.utc).date()
    stmt = (
        select(Generation)
        .where(
            Generation.gen_type.in_((GenerationType.image, GenerationType.video)),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            Generation.is_public_feed.is_(True),
            cast(Generation.created_at, Date) == today,
        )
        .order_by(desc(Generation.created_at))
        .limit(max(limit, 1) * 5)
    )
    cards = await _feed_cards_from_stmt(session, stmt)
    return cards[:limit]


async def get_feed_generation_card(
    session: AsyncSession,
    gen_id: int,
    *,
    require_media: bool = True,
) -> FeedGenerationCard | None:
    stmt = (
        select(Generation)
        .where(
            Generation.id == gen_id,
            Generation.gen_type.in_((GenerationType.image, GenerationType.video)),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            Generation.is_public_feed.is_(True),
        )
        .limit(1)
    )
    cards = await _feed_cards_from_stmt(session, stmt, require_media=require_media)
    return cards[0] if cards else None


def _own_or_empty_feed_source_clause(user_id: int):
    source_gen = aliased(Generation)
    return or_(
        Generation.source_feed_gen_id.is_(None),
        Generation.source_feed_gen_id.in_(
            select(source_gen.id).where(source_gen.user_id == user_id)
        ),
    )


async def share_to_feed(session: AsyncSession, gen_id: int, user_id: int) -> Generation | None:
    result = await session.execute(
        update(Generation)
        .where(
            Generation.id == gen_id,
            Generation.user_id == user_id,
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            or_(Generation.input_params.is_(None), ~Generation.input_params.contains('"canonical_private_video_ref": true')),
            or_(
                Generation.gen_type == GenerationType.video,
                _own_or_empty_feed_source_clause(user_id),
            ),
        )
        .values(
            is_public_feed=True,
        )
        .returning(Generation.id)
    )
    updated_id = result.scalar_one_or_none()
    await session.commit()
    if not updated_id:
        return None

    gen = await get_generation_by_id(session, gen_id)
    if not gen:
        return None

    # Mirror external URLs to local storage so feed images don't expire.
    original_urls = [gen.result_url] if gen.result_url else []
    if gen.result_urls:
        try:
            parsed = json.loads(gen.result_urls)
            if isinstance(parsed, list):
                original_urls = [str(u) for u in parsed if u] or original_urls
        except (json.JSONDecodeError, TypeError):
            pass

    clean_urls: list[str] = []
    for url in original_urls:
        mirrored = await mirror_url(url, subdir="feed")
        clean_urls.append(mirrored or url)

    if clean_urls:
        await session.execute(
            update(Generation)
            .where(Generation.id == updated_id)
            .values(
                result_url=clean_urls[0],
                result_urls=json.dumps(clean_urls, ensure_ascii=False),
            )
        )
        await session.commit()
        gen = await get_generation_by_id(session, gen_id)
    return gen


async def remove_from_feed(session: AsyncSession, gen_id: int, user_id: int) -> Generation | None:
    removed = await session.execute(
        update(Generation)
        .where(
            Generation.id == gen_id,
            Generation.user_id == user_id,
            Generation.is_public_feed.is_(True),
        )
        .values(is_public_feed=False).returning(Generation.id)
    )
    if removed.scalar_one_or_none() is not None:
        await revoke_feed_repeat(session, gen_id)
    await session.commit()
    return await get_generation_by_id(session, gen_id)


async def share_to_library(session: AsyncSession, gen_id: int, user_id: int) -> Generation | None:
    result = await session.execute(
        update(Generation)
        .where(
            Generation.id == gen_id,
            Generation.user_id == user_id,
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
            or_(Generation.input_params.is_(None), ~Generation.input_params.contains('"canonical_private_video_ref": true')),
            _own_or_empty_feed_source_clause(user_id),
        )
        .values(is_prompt_library=True)
        .returning(Generation.id)
    )
    updated_id = result.scalar_one_or_none()
    await session.commit()
    return await get_generation_by_id(session, gen_id) if updated_id else None


async def remove_from_library(session: AsyncSession, gen_id: int, user_id: int) -> Generation | None:
    result = await session.execute(
        select(Generation).where(
            Generation.id == gen_id,
            Generation.user_id == user_id,
            Generation.is_prompt_library.is_(True),
        )
    )
    gen = result.scalar_one_or_none()
    if not gen:
        return None
    gen.is_prompt_library = False
    await session.commit()
    await session.refresh(gen)
    return gen


async def get_public_feed_generation(session: AsyncSession, gen_id: int) -> Generation | None:
    """Return a generation only if it is publicly shared to the feed."""
    result = await session.execute(
        select(Generation).where(
            Generation.id == gen_id,
            Generation.is_public_feed.is_(True),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
        )
    )
    return result.scalar_one_or_none()


async def like_feed_generation(session: AsyncSession, gen_id: int) -> Generation | None:
    await session.execute(
        update(Generation)
        .where(
            Generation.id == gen_id,
            Generation.is_public_feed.is_(True),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
        )
        .values(likes_count=Generation.likes_count + 1)
    )
    await session.commit()
    return await get_generation_by_id(session, gen_id)


async def increment_feed_share(session: AsyncSession, gen_id: int) -> Generation | None:
    await session.execute(
        update(Generation)
        .where(
            Generation.id == gen_id,
            Generation.is_public_feed.is_(True),
            Generation.status == GenerationStatus.done,
            Generation.result_url.is_not(None),
        )
        .values(shares_count=Generation.shares_count + 1)
    )
    await session.commit()
    return await get_generation_by_id(session, gen_id)


# ─── Image Sessions ──────────────────────────────────────────────────────────

async def archive_active_image_sessions(session: AsyncSession, user_id: int) -> None:
    await session.execute(
        update(ImageSession)
        .where(
            ImageSession.user_id == user_id,
            ImageSession.status == ImageSessionStatus.active,
        )
        .values(status=ImageSessionStatus.archived, updated_at=func.now())
    )
    await session.commit()


async def create_image_session(
    session: AsyncSession,
    user_id: int,
    model: str,
    mode: str,
    aspect_ratio: str | None,
    quality: str,
    count: int,
    base_prompt: str | None,
    reference_file_id: str | None = None,
    reference_file_ids: list[str] | None = None,
    reference_url: str | None = None,
    reference_urls: list[str] | None = None,
    *,
    prompt_provenance: Literal["user_supplied"] | None = None,
) -> ImageSession:
    """Create a session without assuming ownership of copied prompt text.

    Only audited server callers accepting the authenticated user's own text may
    pass ``user_supplied``. Never copy this marker from request JSON, another
    session, a feed/library source, or generation metadata. Unreviewed callers
    remain unknown; protected generation lineage still overrides this marker.
    """
    await archive_active_image_sessions(session, user_id)

    normalized_reference_file_ids = [item for item in (reference_file_ids or []) if item]
    if reference_file_id and reference_file_id not in normalized_reference_file_ids:
        normalized_reference_file_ids.insert(0, reference_file_id)

    if isinstance(reference_url, list):
        reference_urls = [str(item) for item in reference_url if item]
        reference_url = next(iter(reference_urls), None)

    normalized_reference_urls = [str(item) for item in (reference_urls or []) if item]
    if reference_url and reference_url not in normalized_reference_urls:
        normalized_reference_urls.insert(0, reference_url)
    if normalized_reference_urls:
        reference_url = normalized_reference_urls[0]

    image_session = ImageSession(
        user_id=user_id,
        model=model,
        mode=mode,
        aspect_ratio=aspect_ratio,
        quality=quality,
        count=count,
        base_prompt=base_prompt,
        last_prompt=base_prompt,
        prompt_provenance=prompt_provenance,
        reference_file_id=reference_file_id,
        reference_file_ids=json.dumps(normalized_reference_file_ids, ensure_ascii=True) if normalized_reference_file_ids else None,
        reference_url=reference_url,
        reference_urls=json.dumps(normalized_reference_urls, ensure_ascii=False) if normalized_reference_urls else None,
        status=ImageSessionStatus.active,
    )
    session.add(image_session)
    await session.commit()
    await session.refresh(image_session)
    return image_session


async def get_image_session(
    session: AsyncSession,
    image_session_id: int,
    user_id: int | None = None,
) -> ImageSession | None:
    stmt = select(ImageSession).where(ImageSession.id == image_session_id)
    if user_id is not None:
        stmt = stmt.where(ImageSession.user_id == user_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_active_image_session(session: AsyncSession, user_id: int) -> ImageSession | None:
    result = await session.execute(
        select(ImageSession)
        .where(
            ImageSession.user_id == user_id,
            ImageSession.status == ImageSessionStatus.active,
        )
        .order_by(desc(ImageSession.updated_at))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_image_sessions_by_ids(
    session: AsyncSession,
    image_session_ids: list[int],
) -> dict[int, ImageSession]:
    ids = sorted({int(item) for item in image_session_ids if item})
    if not ids:
        return {}
    result = await session.execute(select(ImageSession).where(ImageSession.id.in_(ids)))
    return {item.id: item for item in result.scalars().all()}


async def update_image_session_reference(
    session: AsyncSession,
    image_session_id: int,
    reference_file_id: str | None,
) -> None:
    await session.execute(
        update(ImageSession)
        .where(ImageSession.id == image_session_id)
        .values(reference_file_id=reference_file_id, updated_at=func.now())
    )
    await session.commit()


async def update_image_session_references(
    session: AsyncSession,
    image_session_id: int,
    reference_file_ids: list[str],
    mode: str | None = None,
    *,
    reference_urls: list[str] | None = None,
) -> None:
    normalized_reference_file_ids = [item for item in reference_file_ids if item]
    normalized_reference_urls = list(dict.fromkeys(
        item.strip() for item in (reference_urls or []) if isinstance(item, str) and item.strip()
    ))
    lead_reference_file_id = normalized_reference_file_ids[0] if normalized_reference_file_ids else None
    values = {
        "reference_file_id": lead_reference_file_id,
        "reference_file_ids": json.dumps(normalized_reference_file_ids, ensure_ascii=True) if normalized_reference_file_ids else None,
        "reference_url": normalized_reference_urls[0] if normalized_reference_urls else None,
        "reference_urls": json.dumps(normalized_reference_urls, ensure_ascii=True) if normalized_reference_urls else None,
        "updated_at": func.now(),
    }
    if mode:
        values["mode"] = mode
    await session.execute(
        update(ImageSession)
        .where(ImageSession.id == image_session_id)
        .values(**values)
    )
    await session.commit()


async def update_image_session_base_prompt(
    session: AsyncSession,
    image_session_id: int,
    base_prompt: str | None,
) -> None:
    await session.execute(
        update(ImageSession)
        .where(ImageSession.id == image_session_id)
        .values(base_prompt=base_prompt, updated_at=func.now())
    )
    await session.commit()


async def update_image_session_last_prompt(
    session: AsyncSession,
    image_session_id: int,
    last_prompt: str | None,
) -> None:
    await session.execute(
        update(ImageSession)
        .where(ImageSession.id == image_session_id)
        .values(last_prompt=last_prompt, updated_at=func.now())
    )
    await session.commit()


async def update_image_session_last_result(
    session: AsyncSession,
    image_session_id: int,
    result_url: str | None,
    generation_id: int | None,
) -> None:
    await session.execute(
        update(ImageSession)
        .where(ImageSession.id == image_session_id)
        .values(
            last_result_url=result_url,
            last_generation_id=generation_id,
            updated_at=func.now(),
        )
    )
    await session.commit()


async def get_last_session_generation(
    session: AsyncSession,
    image_session_id: int,
) -> Generation | None:
    result = await session.execute(
        select(Generation)
        .where(Generation.image_session_id == image_session_id)
        .order_by(desc(Generation.created_at))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_user_history(
    session: AsyncSession,
    user_id: int,
    limit: int = 20,
    offset: int = 0,
) -> list[Generation]:
    result = await session.execute(
        select(Generation)
        .where(Generation.user_id == user_id)
        .order_by(desc(Generation.created_at), desc(Generation.id))
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_user_active_generations(session: AsyncSession, user_id: int) -> list[Generation]:
    result = await session.execute(
        select(Generation)
        .where(
            Generation.user_id == user_id,
            Generation.status.in_([GenerationStatus.pending, GenerationStatus.processing]),
        )
        .order_by(desc(Generation.created_at), desc(Generation.id))
    )
    items = result.scalars().all()
    if isawaitable(items):
        items = await items
    return list(items)


async def count_user_active_generations(session: AsyncSession, user_id: int) -> float:
    cutoff = datetime.now(timezone.utc) - ACTIVE_GENERATION_WINDOW
    result = await session.execute(
        select(func.count())
        .select_from(Generation)
        .where(
            Generation.user_id == user_id,
            Generation.status.in_([GenerationStatus.pending, GenerationStatus.processing]),
            Generation.created_at >= cutoff,
        )
    )
    return result.scalar_one()


async def count_generations_today(session: AsyncSession) -> float:
    start_utc, end_utc = moscow_day_bounds_utc()
    result = await session.execute(
        select(func.count())
        .select_from(Generation)
        .where(
            Generation.created_at >= start_utc,
            Generation.created_at < end_utc,
        )
    )
    return result.scalar_one()


# ─── Transactions ─────────────────────────────────────────────────────────────

async def get_transaction_by_external_id(
    session: AsyncSession,
    external_id: str,
) -> Transaction | None:
    result = await session.execute(select(Transaction).where(Transaction.external_id == external_id))
    return result.scalar_one_or_none()


async def create_transaction(
    session: AsyncSession,
    user_id: int,
    amount_rub: float,
    credits: float,
    provider: PaymentProvider,
    external_id: str | None = None,
    *,
    provider_amount_minor: int | None = None,
    provider_currency: str | None = None,
) -> Transaction:
    if provider == PaymentProvider.tbank:
        from db.payment_refunds import money_minor
        provider_amount_minor = money_minor(amount_rub)
        provider_currency = "rub"
    tx = Transaction(
        user_id=user_id,
        amount_rub=amount_rub,
        credits=credits,
        provider=provider,
        external_id=external_id,
        status=TransactionStatus.pending,
        provider_amount_minor=provider_amount_minor,
        provider_currency=provider_currency,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)
    return tx


async def confirm_transaction(
    session: AsyncSession, external_id: str
) -> Transaction | None:
    # Atomically confirm a payment only once. Repeated provider webhooks
    # should not be able to re-mark an already processed transaction as paid.
    result = await session.execute(
        update(Transaction)
        .where(
            Transaction.external_id == external_id,
            Transaction.status == TransactionStatus.pending,
        )
        .values(status=TransactionStatus.paid)
        .returning(Transaction)
    )
    tx = result.scalar_one_or_none()
    await session.commit()
    return tx


async def confirm_transaction_and_add_credits(
    session: AsyncSession,
    external_id: str,
    *,
    entry_type: str = "payment_credit",
    note: str | None = None,
) -> tuple[Transaction, float] | None:
    from db.models import PaymentRefundNotice
    from db.payment_refunds import lock_payment_identity

    await lock_payment_identity(session, external_id)
    notice = await session.get(PaymentRefundNotice, external_id)
    if notice is not None:
        current_provider = await session.scalar(
            select(Transaction.provider).where(Transaction.external_id == external_id)
        )
        if current_provider is not None and current_provider != PaymentProvider(notice.provider):
            from db.payment_refunds import RefundNeedsReconciliation
            await session.rollback()
            raise RefundNeedsReconciliation("Payment/refund notice provider mismatch")
        await session.execute(
            update(Transaction).where(
                Transaction.external_id == external_id,
                Transaction.provider == PaymentProvider(notice.provider),
                Transaction.status == TransactionStatus.pending,
            ).values(status=TransactionStatus.refunded)
        )
        await session.commit()
        return None
    result = await session.execute(
        update(Transaction)
        .where(
            Transaction.external_id == external_id,
            Transaction.status == TransactionStatus.pending,
        )
        .values(status=TransactionStatus.paid)
        .returning(Transaction)
    )
    tx = result.scalar_one_or_none()
    if not tx:
        await session.rollback()
        return None

    balance_result = await session.execute(
        update(User)
        .where(User.id == tx.user_id)
        .values(credits=User.credits + tx.credits)
        .returning(User.credits)
    )
    new_balance = balance_result.scalar_one()
    await _insert_credit_ledger(
        session,
        user_id=tx.user_id,
        delta=tx.credits,
        balance_after=new_balance,
        entry_type=entry_type,
        source_type="transaction",
        source_id=str(tx.id),
        note=note or f"Payment confirmed via {tx.provider}",
    )
    await session.commit()
    return tx, new_balance


async def confirm_transaction_by_id(
    session: AsyncSession,
    tx_id: int,
    *,
    external_id: str | None = None,
) -> Transaction | None:
    values: dict[str, object] = {"status": TransactionStatus.paid}
    if external_id is not None:
        values["external_id"] = external_id

    result = await session.execute(
        update(Transaction)
        .where(
            Transaction.id == tx_id,
            Transaction.status == TransactionStatus.pending,
        )
        .values(**values)
        .returning(Transaction)
    )
    tx = result.scalar_one_or_none()
    await session.commit()
    return tx


async def get_last_tbank_transaction(
    session: AsyncSession,
    user_id: int,
) -> Transaction | None:
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.user_id == user_id,
            Transaction.provider == PaymentProvider.tbank,
        )
        .order_by(desc(Transaction.created_at), desc(Transaction.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_last_cancellable_tbank_transaction(
    session: AsyncSession,
    user_id: int,
) -> Transaction | None:
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.user_id == user_id,
            Transaction.provider == PaymentProvider.tbank,
            Transaction.status.in_((TransactionStatus.pending, TransactionStatus.paid)),
        )
        .order_by(desc(Transaction.created_at), desc(Transaction.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def set_transaction_status(
    session: AsyncSession,
    external_id: str,
    status: TransactionStatus,
) -> Transaction | None:
    if status != TransactionStatus.failed:
        raise ValueError("Use the atomic payment confirmation/refund operation")

    # Failed webhook and operator transitions must serialize with CONFIRMED
    # and refund settlement. A refund notice is authoritative and must never
    # be superseded by a late failure notification.
    from db.models import PaymentRefundNotice
    from db.payment_refunds import lock_payment_identity

    await lock_payment_identity(session, external_id)
    if await session.get(PaymentRefundNotice, external_id) is not None:
        await session.rollback()
        return None
    result = await session.execute(
        update(Transaction)
        .where(
            Transaction.external_id == external_id,
            Transaction.status == TransactionStatus.pending,
        )
        .values(status=TransactionStatus.failed)
        .returning(Transaction)
    )
    changed = result.scalar_one_or_none()
    await session.commit()
    return changed


# ─── Referral Withdrawals ────────────────────────────────────────────────────

async def convert_referral_balance_to_credits(
    session: AsyncSession,
    *,
    user_id: int,
    amount_rub: float,
    rub_per_credit: float,
) -> ReferralWithdrawalRequest:
    snapshot = await get_user_referral_balance_snapshot(session, user_id, lock_user=True)
    if snapshot is None:
        raise ValueError(f"User {user_id} not found")
    if amount_rub > snapshot.available_to_withdraw + 1e-9:
        raise InsufficientReferralBalanceError(snapshot.available_to_withdraw)
    if rub_per_credit <= 0:
        raise ValueError("rub_per_credit must be greater than zero")

    user = snapshot.user
    available_balance = float(user.referral_balance or 0.0)
    credits_delta = float(
        (Decimal(str(amount_rub)) / Decimal(str(rub_per_credit))).quantize(
            Decimal("0.001"),
            rounding=ROUND_HALF_UP,
        )
    )
    if credits_delta <= 0:
        raise ValueError("Referral exchange rate must produce a positive credit amount")

    user.referral_balance = max(0.0, available_balance - amount_rub)
    user.credits = float(user.credits or 0.0) + credits_delta

    request = ReferralWithdrawalRequest(
        user_id=user_id,
        amount_rub=amount_rub,
        payout_details="AUTO_CREDITS",
        status=WithdrawalStatus.approved,
        admin_tg_id=0,
        admin_note=f"Auto-converted to kisses at {rub_per_credit:g} RUB per credit",
        reviewed_at=func.now(),
    )
    session.add(request)
    await session.flush()
    await _insert_credit_ledger(
        session,
        user_id=user_id,
        delta=credits_delta,
        balance_after=float(user.credits or 0.0),
        entry_type="referral_exchange",
        source_type="referral_withdrawal",
        source_id=str(request.id),
        note=f"Referral balance converted to kisses: {amount_rub:g} RUB -> {credits_delta:g} credits",
    )
    await session.commit()
    await session.refresh(request)
    setattr(request, "amount_credits", credits_delta)
    return request


async def create_withdrawal_request(
    session: AsyncSession,
    *,
    user_id: int,
    amount_rub: float,
    payout_details: str,
) -> ReferralWithdrawalRequest:
    snapshot = await get_user_referral_balance_snapshot(session, user_id, lock_user=True)
    if snapshot is None:
        raise ValueError(f"User {user_id} not found")
    if amount_rub > snapshot.available_to_withdraw + 1e-9:
        raise InsufficientReferralBalanceError(snapshot.available_to_withdraw)

    request = ReferralWithdrawalRequest(
        user_id=user_id,
        amount_rub=amount_rub,
        payout_details=payout_details,
        status=WithdrawalStatus.pending,
    )
    session.add(request)
    await session.commit()
    await session.refresh(request)
    return request


async def get_withdrawal_request(
    session: AsyncSession,
    request_id: int,
) -> WithdrawalRequestView | None:
    result = await session.execute(
        select(ReferralWithdrawalRequest, User)
        .join(User, ReferralWithdrawalRequest.user_id == User.id)
        .where(ReferralWithdrawalRequest.id == request_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    request, user = row
    return WithdrawalRequestView(request=request, user=user)


async def get_pending_withdrawal_requests(
    session: AsyncSession,
    *,
    limit: int = 20,
) -> list[WithdrawalRequestView]:
    result = await session.execute(
        select(ReferralWithdrawalRequest, User)
        .join(User, ReferralWithdrawalRequest.user_id == User.id)
        .where(ReferralWithdrawalRequest.status == WithdrawalStatus.pending)
        .order_by(desc(ReferralWithdrawalRequest.created_at))
        .limit(limit)
    )
    return [WithdrawalRequestView(request=request, user=user) for request, user in result.all()]


async def get_user_withdrawal_requests(
    session: AsyncSession,
    user_id: int,
    *,
    limit: int = 5,
) -> list[ReferralWithdrawalRequest]:
    result = await session.execute(
        select(ReferralWithdrawalRequest)
        .where(ReferralWithdrawalRequest.user_id == user_id)
        .order_by(desc(ReferralWithdrawalRequest.created_at))
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_user_pending_withdrawal_total(session: AsyncSession, user_id: int) -> float:
    result = await session.execute(
        select(func.coalesce(func.sum(ReferralWithdrawalRequest.amount_rub), 0.0))
        .where(
            ReferralWithdrawalRequest.user_id == user_id,
            ReferralWithdrawalRequest.status == WithdrawalStatus.pending,
        )
    )
    return float(result.scalar_one())


async def _active_price_plan_rub_per_credit(session: AsyncSession) -> float:
    result = await session.execute(
        select(PricePlan)
        .where(
            PricePlan.is_active.is_(True),
            PricePlan.credits > 0,
            PricePlan.price_rub > 0,
        )
        .order_by(desc(PricePlan.credits), desc(PricePlan.sort_order), desc(PricePlan.id))
    )
    plans = list(result.scalars().all())
    if not plans:
        return 0.0
    rub_per_credit = min(
        (Decimal(str(plan.price_rub)) / Decimal(str(plan.credits)))
        for plan in plans
        if float(plan.credits or 0) > 0 and float(plan.price_rub or 0) > 0
    )
    return float(rub_per_credit)


def feed_remix_royalty_rub(credits_spent: float | int, rub_per_credit: float | int) -> float:
    if Decimal(str(credits_spent or 0)) <= 0:
        return 0.0
    reward = Decimal(str(settings.FEED_REMIX_REWARD_RUB or 0))
    return float(reward.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if reward > 0 else 0.0


async def get_user_feed_remix_reward_rub(session: AsyncSession, user_id: int) -> float:
    earned_result = await session.execute(
        select(func.coalesce(func.sum(FeedRemixPayout.amount_rub), 0.0)).where(
            FeedRemixPayout.source_user_id == user_id,
        )
    )
    earned_total = float(earned_result.scalar_one() or 0.0)

    user_result = await session.execute(select(User.referral_balance).where(User.id == user_id))
    referral_balance = float(user_result.scalar_one() or 0.0)

    pending_result = await session.execute(
        select(func.coalesce(func.sum(ReferralWithdrawalRequest.amount_rub), 0.0)).where(
            ReferralWithdrawalRequest.user_id == user_id,
            ReferralWithdrawalRequest.status == WithdrawalStatus.pending,
        )
    )
    pending_total = float(pending_result.scalar_one() or 0.0)
    available_balance = max(0.0, referral_balance - pending_total)

    return max(0.0, min(earned_total, available_balance))


async def get_user_referral_balance_snapshot(
    session: AsyncSession,
    user_id: int,
    *,
    lock_user: bool = False,
) -> ReferralBalanceSnapshot | None:
    query = select(User).where(User.id == user_id)
    if lock_user:
        query = query.with_for_update()

    user = (await session.execute(query)).scalar_one_or_none()
    if user is None:
        return None

    pending_withdrawals = await get_user_pending_withdrawal_total(session, user_id)
    total_earned = float(user.referral_balance or 0.0)
    available_to_withdraw = max(0.0, total_earned - pending_withdrawals)
    return ReferralBalanceSnapshot(
        user=user,
        total_earned=total_earned,
        pending_withdrawals=pending_withdrawals,
        available_to_withdraw=available_to_withdraw,
    )


async def set_withdrawal_status(
    session: AsyncSession,
    request_id: int,
    *,
    status: WithdrawalStatus,
    admin_tg_id: int,
    admin_note: str | None = None,
) -> WithdrawalRequestView | None:
    request = (
        await session.execute(
            select(ReferralWithdrawalRequest)
            .where(
                ReferralWithdrawalRequest.id == request_id,
                ReferralWithdrawalRequest.status == WithdrawalStatus.pending,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if request is None:
        return None

    if status == WithdrawalStatus.approved:
        user = (
            await session.execute(
                select(User).where(User.id == request.user_id).with_for_update()
            )
        ).scalar_one()
        available_balance = float(user.referral_balance or 0.0)
        if request.amount_rub > available_balance + 1e-9:
            raise InsufficientReferralBalanceError(available_balance)
        user.referral_balance = available_balance - request.amount_rub

    request.status = status
    request.admin_tg_id = admin_tg_id
    request.admin_note = admin_note
    request.reviewed_at = datetime.now(timezone.utc)

    await session.commit()
    return await get_withdrawal_request(session, request_id)


async def get_revenue_today(session: AsyncSession) -> float:
    start_utc, end_utc = moscow_day_bounds_utc()
    result = await session.execute(
        select(func.coalesce(func.sum(net_paid_amount_expr()), 0))
        .where(
            Transaction.status == TransactionStatus.paid,
            Transaction.created_at >= start_utc,
            Transaction.created_at < end_utc,
        )
    )
    return float(result.scalar_one())


# ─── Price Plans ─────────────────────────────────────────────────────────────

async def get_active_price_plans(session: AsyncSession) -> list[PricePlan]:
    result = await session.execute(
        select(PricePlan)
        .options(selectinload(PricePlan.tribute_products))
        .where(PricePlan.is_active.is_(True))
        .order_by(PricePlan.sort_order)
    )
    return list(result.scalars().all())


async def get_price_plan_by_key(session: AsyncSession, key: str) -> PricePlan | None:
    result = await session.execute(select(PricePlan).options(selectinload(PricePlan.tribute_products)).where(PricePlan.key == key))
    return result.scalar_one_or_none()


async def upsert_price_plan(
    session: AsyncSession,
    key: str,
    label: str,
    credits: float,
    price_rub: float,
    sort_order: int = 0,
) -> PricePlan:
    plan = await get_price_plan_by_key(session, key)
    if plan:
        plan.label = label
        plan.credits = credits
        plan.price_rub = price_rub
        plan.sort_order = sort_order
    else:
        plan = PricePlan(key=key, label=label, credits=credits, price_rub=price_rub, sort_order=sort_order)
        session.add(plan)
    await session.commit()
    await session.refresh(plan)
    return plan


async def toggle_price_plan(session: AsyncSession, key: str) -> bool | None:
    plan = await get_price_plan_by_key(session, key)
    if not plan:
        return None
    plan.is_active = not plan.is_active
    await session.commit()
    return plan.is_active


# ─── Model Costs ─────────────────────────────────────────────────────────────

async def get_all_model_costs(session: AsyncSession) -> list[ModelCost]:
    result = await session.execute(
        select(ModelCost)
        .where(ModelCost.is_active.is_(True))
        .order_by(ModelCost.gen_type, ModelCost.display_name, ModelCost.model_key)
    )
    return list(result.scalars().all())


async def get_model_cost(session: AsyncSession, model_key: str) -> ModelCost | None:
    result = await session.execute(
        select(ModelCost).where(ModelCost.model_key == model_key)
    )
    return result.scalar_one_or_none()


async def get_model_cost_by_id(session: AsyncSession, model_cost_id: int) -> ModelCost | None:
    result = await session.execute(
        select(ModelCost).where(ModelCost.id == model_cost_id)
    )
    return result.scalar_one_or_none()


def _image_unlimited_model_key(model_key: str) -> str:
    return str(model_key or "").split("__", 1)[0]


async def has_unlimited_image_model(
    session: AsyncSession,
    user_id: int,
    model_key: str,
) -> bool:
    normalized = _image_unlimited_model_key(model_key)
    if not normalized:
        return False
    result = await session.execute(
        select(UserImageModelUnlimited.id)
        .where(
            UserImageModelUnlimited.user_id == user_id,
            UserImageModelUnlimited.model_key == normalized,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def get_user_unlimited_image_model_keys(
    session: AsyncSession,
    user_id: int,
) -> set[str]:
    result = await session.execute(
        select(UserImageModelUnlimited.model_key).where(
            UserImageModelUnlimited.user_id == user_id
        )
    )
    return {str(value) for value in result.scalars().all()}


async def get_user_unlimited_image_model_ids(
    session: AsyncSession,
    user_id: int,
) -> set[int]:
    result = await session.execute(
        select(ModelCost.id)
        .join(
            UserImageModelUnlimited,
            UserImageModelUnlimited.model_key == ModelCost.model_key,
        )
        .where(
            UserImageModelUnlimited.user_id == user_id,
            ModelCost.gen_type == GenerationType.image,
            ModelCost.is_active.is_(True),
        )
    )
    return {int(value) for value in result.scalars().all()}


async def set_user_image_model_unlimited(
    session: AsyncSession,
    *,
    user_id: int,
    model_cost_id: int,
    enabled: bool,
    admin_tg_id: int | None = None,
) -> bool:
    model_cost = await get_model_cost_by_id(session, model_cost_id)
    if not model_cost:
        raise ValueError("Image model not found")
    gen_type = getattr(model_cost.gen_type, "value", model_cost.gen_type)
    if gen_type != GenerationType.image.value:
        raise ValueError("Only image models can be unlimited")

    model_key = _image_unlimited_model_key(model_cost.model_key)
    if enabled:
        existing = await session.execute(
            select(UserImageModelUnlimited).where(
                UserImageModelUnlimited.user_id == user_id,
                UserImageModelUnlimited.model_key == model_key,
            )
        )
        if existing.scalar_one_or_none() is None:
            session.add(
                UserImageModelUnlimited(
                    user_id=user_id,
                    model_key=model_key,
                    created_by_admin_tg_id=admin_tg_id,
                )
            )
            await session.commit()
        logger.info(
            "Image model unlimited enabled user=%s model=%s admin_tg_id=%s",
            user_id,
            model_key,
            admin_tg_id,
        )
        return True

    await session.execute(
        delete(UserImageModelUnlimited).where(
            UserImageModelUnlimited.user_id == user_id,
            UserImageModelUnlimited.model_key == model_key,
        )
    )
    await session.commit()
    logger.info(
        "Image model unlimited disabled user=%s model=%s admin_tg_id=%s",
        user_id,
        model_key,
        admin_tg_id,
    )
    return False


async def clear_user_image_model_unlimited(
    session: AsyncSession,
    user_id: int,
    *,
    admin_tg_id: int | None = None,
) -> int:
    result = await session.execute(
        delete(UserImageModelUnlimited)
        .where(UserImageModelUnlimited.user_id == user_id)
        .returning(UserImageModelUnlimited.id)
    )
    removed = len(result.scalars().all())
    await session.commit()
    logger.info(
        "Image model unlimited cleared user=%s removed=%s admin_tg_id=%s",
        user_id,
        removed,
        admin_tg_id,
    )
    return removed


async def charge_image_generation(
    session: AsyncSession,
    *,
    user_id: int,
    model_key: str,
    amount: float,
    source_type: str | None = None,
    source_id: str | None = None,
    note: str | None = None,
) -> ImageGenerationCharge:
    if await has_unlimited_image_model(session, user_id, model_key):
        logger.info(
            "Image generation unlimited charge bypass user=%s model=%s nominal_credits=%s",
            user_id,
            _image_unlimited_model_key(model_key),
            amount,
        )
        return ImageGenerationCharge(allowed=True, charged_credits=0.0, unlimited=True)

    charged = float(amount or 0)
    if charged <= 0:
        return ImageGenerationCharge(allowed=True, charged_credits=0.0, unlimited=False)

    allowed = await spend_credits(
        session,
        user_id,
        charged,
        source_type=source_type,
        source_id=source_id,
        note=note,
    )
    return ImageGenerationCharge(
        allowed=bool(allowed),
        charged_credits=charged if allowed else 0.0,
        unlimited=False,
    )


async def get_first_active_model_cost(session: AsyncSession, keys: list[str]) -> ModelCost | None:
    result = await session.execute(
        select(ModelCost)
        .where(ModelCost.is_active.is_(True), ModelCost.model_key.in_(keys))
    )
    costs = {cost.model_key: cost for cost in result.scalars().all()}
    for key in keys:
        if key in costs:
            return costs[key]
    return None


async def resolve_image_model_cost(
    session: AsyncSession,
    model_key: str,
    *,
    quality: str | None = None,
) -> ModelCost | None:
    from core.neironych_nano3_contract import MULTI_IMAGE_MODELS

    if model_key in MULTI_IMAGE_MODELS:
        base = await get_first_active_model_cost(session, [model_key])
        if base is None or float(base.credits or 0) <= 0:
            return None
        if image_pricing_keys(model_key, quality) == [model_key]:
            return base
        variant = await get_first_active_model_cost(session, image_pricing_keys(model_key, quality))
        return variant if variant is not None and float(variant.credits or 0) > 0 else None
    return await get_first_active_model_cost(session, image_pricing_keys(model_key, quality))


async def resolve_video_model_cost(
    session: AsyncSession,
    model_key: str,
    *,
    duration: int | None = None,
    resolution: str | None = None,
) -> ModelCost | None:
    return await get_first_active_model_cost(
        session,
        video_pricing_keys(model_key, duration=duration, resolution=resolution),
    )


async def set_model_cost(session: AsyncSession, model_key: str, credits: float) -> bool:
    result = await session.execute(
        update(ModelCost)
        .where(ModelCost.model_key == model_key)
        .values(credits=credits)
        .returning(ModelCost.id)
    )
    await session.commit()
    return result.scalar_one_or_none() is not None


async def set_model_family_costs(
    session: AsyncSession,
    model_roots: tuple[str, ...] | list[str],
    credits: float,
) -> int:
    """Set one commercial price across base, mode and quality variants.

    A root matches both the exact model key and pricing variants using the
    ``<root>__...`` convention. This keeps the admin's commercial model price
    authoritative even when ``resolve_image_model_cost`` prefers a quality
    variant over the base row.
    """
    roots = tuple(dict.fromkeys(str(root).strip() for root in model_roots if str(root).strip()))
    if not roots:
        return 0

    clauses = []
    for root in roots:
        clauses.append(ModelCost.model_key == root)
        clauses.append(ModelCost.model_key.startswith(f"{root}__"))

    result = await session.execute(
        update(ModelCost)
        .where(or_(*clauses))
        .values(credits=credits)
        .returning(ModelCost.id)
    )
    updated_ids = list(result.scalars().all())
    await session.commit()
    return len(updated_ids)


async def set_model_family_quality_costs(
    session: AsyncSession,
    model_roots: tuple[str, ...] | list[str],
    quality: str,
    credits: float,
    *,
    sync_base: bool = False,
) -> int:
    """Set one quality tier across all internal routes of a commercial model."""
    roots = tuple(dict.fromkeys(str(root).strip() for root in model_roots if str(root).strip()))
    quality = str(quality).strip()
    if not roots or not quality:
        return 0

    keys = [pricing_variant_key(root, quality=quality) for root in roots]
    clauses = [ModelCost.model_key.in_(keys)]
    if sync_base:
        clauses.append(ModelCost.model_key.in_(roots))

    result = await session.execute(
        update(ModelCost)
        .where(or_(*clauses))
        .values(credits=credits)
        .returning(ModelCost.id)
    )
    updated_ids = list(result.scalars().all())
    await session.commit()
    return len(updated_ids)


async def set_model_resolution_cost(
    session: AsyncSession,
    model_root: str,
    resolution: str,
    credits: float,
    *,
    sync_base: bool = False,
) -> int:
    """Atomically update one resolution tariff and, optionally, its base fallback."""
    root = str(model_root or "").strip()
    resolution = str(resolution or "").strip()
    if not root or not resolution:
        return 0

    keys = [pricing_variant_key(root, resolution=resolution)]
    if sync_base:
        keys.append(root)

    result = await session.execute(
        update(ModelCost)
        .where(ModelCost.model_key.in_(keys))
        .values(credits=credits)
        .returning(ModelCost.id)
    )
    updated_ids = list(result.scalars().all())
    expected = len(set(keys))
    if len(updated_ids) != expected:
        await session.rollback()
        return 0
    await session.commit()
    return len(updated_ids)



async def persist_neironych_nano2_submission(
    session: AsyncSession, gen_id: int, task_id: str, snapshot: dict,
) -> bool:
    """Single-use durable admission; no paid POST may precede this commit."""
    from api.neironych_nano2 import MODEL, SNAPSHOT_KEY

    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    params = parse_input_params(gen.input_params) if gen is not None else {}
    if (gen is None or gen.model != MODEL or gen.gen_type != GenerationType.image
            or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.task_id != task_id or params.get(SNAPSHOT_KEY) or params.get("nexus_submission")
            or snapshot.get("model_key") != MODEL):
        await session.commit()
        return False
    params[SNAPSHOT_KEY] = snapshot
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def persist_neironych_nano3_submission(
    session: AsyncSession, gen_id: int, task_id: str, snapshot: dict,
) -> bool:
    """Single-use durable admission; no paid POST may precede this commit."""
    from api.neironych_nano3 import snapshot_key
    from core.neironych_nano3_contract import MULTI_IMAGE_MODELS

    model_key = snapshot.get("model_key")
    if model_key not in MULTI_IMAGE_MODELS:
        return False
    key = snapshot_key(model_key)

    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    params = parse_input_params(gen.input_params) if gen is not None else {}
    if (gen is None or gen.model != model_key or gen.gen_type != GenerationType.image
            or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.task_id != task_id or params.get(key) or params.get("nexus_submission")
            or snapshot.get("model_key") != gen.model):
        await session.commit()
        return False
    params[key] = snapshot
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def persist_neironych_nano_pro_submission(
    session: AsyncSession, gen_id: int, task_id: str, snapshot: dict,
) -> bool:
    """Single-use durable admission; no paid POST may precede this commit."""
    from api.neironych_nano_pro_runtime import NANO_PRO_MODELS, SNAPSHOT_KEY

    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    params = parse_input_params(gen.input_params) if gen is not None else {}
    if (gen is None or gen.model not in NANO_PRO_MODELS or gen.gen_type != GenerationType.image
            or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.task_id != task_id or params.get(SNAPSHOT_KEY) or params.get("nexus_submission")
            or snapshot.get("model_key") != gen.model):
        await session.commit()
        return False
    params[SNAPSHOT_KEY] = snapshot
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True


async def persist_neironych_gpt_submission(
    session: AsyncSession, gen_id: int, task_id: str, snapshot: dict,
) -> bool:
    """Single-use durable admission; no paid POST may precede this commit."""
    from api.neironych_gpt_image import MODELS, SNAPSHOT_KEY

    gen = (await session.execute(
        select(Generation).where(Generation.id == gen_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    params = parse_input_params(gen.input_params) if gen is not None else {}
    if (gen is None or gen.model not in MODELS or gen.gen_type != GenerationType.image
            or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.task_id != task_id or params.get(SNAPSHOT_KEY) or params.get("nexus_submission")
            or snapshot.get("model_key") != gen.model):
        await session.commit()
        return False
    params[SNAPSHOT_KEY] = snapshot
    gen.input_params = json.dumps(params, ensure_ascii=False)
    await session.commit()
    await _publish_generation_update(gen)
    return True
