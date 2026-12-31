"""Transaction-only common payment foundation. No route, worker or real adapter.

All functions called in owned transaction, except the fake-adapter runner below.
No provider call is ever allowed while a database transaction is held.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.canonical_generation import AdmissionError, adjust_balance_in
from db.canonical_payment_models import CanonicalPayment, CanonicalPaymentNotice
from db.models import (
    CreditLedgerEntry,
    PaymentProvider,
    PaymentRefundEvent,
    PlatformIdentity,
    PricePlan,
    Transaction,
    TransactionStatus,
    User,
)
from payments.tbank import make_token

ACTIVE = ("pending", "creating", "unknown", "awaiting", "review")
REFUND = ("REFUNDED", "PARTIAL_REFUNDED")
REFUND_REVIEW = ("REFUND_REVIEW", "PARTIAL_REFUND_REVIEW")
REVIEW_NOTICE = ("CAPTURE_REVIEW", *REFUND_REVIEW)
FAILED = ("REJECTED", "CANCELED", "DEADLINE_EXPIRED", "REVERSED")
PENDING = ("NEW", "FORM_SHOWED", "AUTHORIZED", "CONFIRMING", "REFUNDING")
QUANTUM = Decimal("0.000001")


class PaymentConflict(ValueError):
    pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _amount(value: object, *, positive: bool = False) -> int:
    if type(value) is not int or not (int(positive) <= value <= 10**12):
        raise PaymentConflict("Invalid minor units")
    return value


def _decimal(value: object) -> Decimal:
    try:
        n = Decimal(str(value))
        if not n.is_finite() or abs(n) >= Decimal("10000000000"):
            raise PaymentConflict("Invalid credits")
        return n.quantize(QUANTUM, rounding=ROUND_HALF_UP)
    except ArithmeticError as exc:
        raise PaymentConflict("Invalid credits") from exc


def _external(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise PaymentConflict("Invalid external identity")
    return value


@dataclass(frozen=True)
class Merchant:
    alias: str
    terminal_hash: str

    def __post_init__(self):
        # Only explicitly configured isolated DEMO merchants; no production route.
        if not re.fullmatch(r"demo-[a-zA-Z0-9_-]{1,58}", self.alias) or not re.fullmatch(r"[0-9a-f]{64}", self.terminal_hash):
            raise PaymentConflict("Invalid demo merchant")


@dataclass(frozen=True)
class Order:
    invoice_id: str
    merchant: Merchant
    price_minor: int
    external_id: str | None
    receipt_email: str | None = None

    @property
    def order_id(self):
        return UUID(self.invoice_id).hex


@dataclass(frozen=True)
class BankRead:
    """Trusted adapter read, never a user or webhook payload."""
    merchant: str
    terminal_hash: str
    order_id: str
    external_id: str
    currency: str
    amount_minor: int
    status: str


@dataclass(frozen=True)
class InitResult:
    proof: BankRead
    checkout_url: str


def safe_checkout(url: object, hosts: frozenset[str]) -> str | None:
    if not isinstance(url, str) or not 1 <= len(url) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in url):
        return None
    try:
        split = urlsplit(url)
        if (split.scheme != "https" or split.hostname not in hosts or split.username or split.password
                or split.port not in (None, 443) or split.fragment or not split.path or "\\" in url):
            return None
    except ValueError:
        return None
    return url


def validate_email(value: object) -> str:
    # T-Bank receipt contract: bounded ASCII address, no display name/control or injection.
    if not isinstance(value, str) or len(value) > 64 or not re.fullmatch(
        r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", value
    ) or ".." in value or value.split("@")[0].startswith(".") or value.split("@")[0].endswith("."):
        raise PaymentConflict("Invalid receipt email")
    if any(part.startswith("-") or part.endswith("-") for part in value.split("@")[1].split(".")):
        raise PaymentConflict("Invalid receipt email")
    return value


class DemoAdapter(Protocol):
    merchant: Merchant
    async def init(self, order: Order) -> InitResult | BankRead | None: ...
    async def read(self, order: Order) -> BankRead | None: ...


def _order(row: CanonicalPayment) -> Order:
    return Order(row.id, Merchant(row.merchant, row.terminal_hash), row.price_minor, row.external_id, row.receipt_email)


async def _locked(session: AsyncSession, invoice_id: str) -> CanonicalPayment:
    row = await session.scalar(select(CanonicalPayment).where(
        CanonicalPayment.id == invoice_id).with_for_update().execution_options(populate_existing=True))
    if not row:
        raise PaymentConflict("Invoice unavailable")
    return row


async def _has_review(session: AsyncSession, user_id: int) -> bool:
    return bool(await session.scalar(select(CanonicalPaymentNotice.id)
        .join(CanonicalPayment, CanonicalPayment.id == CanonicalPaymentNotice.invoice_id)
        .where(CanonicalPayment.user_id == user_id, CanonicalPayment.state != "refunded",
               CanonicalPaymentNotice.state.in_(REVIEW_NOTICE)).limit(1)))


async def admit(session: AsyncSession, *, actor: int, merchant: Merchant, plan_key: str,
                request_key: str, expected_price_minor: int, expected_credits: Decimal,
                receipt_email: str | None = None) -> CanonicalPayment:
    """Server-only admission primitive; no referral-bearing accounts until atomic policy exists."""
    if type(actor) is not int or actor <= 0 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", request_key):
        raise PaymentConflict("Invalid actor or key")
    expected = _decimal(expected_credits)
    email = validate_email(receipt_email) if receipt_email is not None else None
    price = _amount(expected_price_minor, positive=True)
    identity = await session.scalar(select(PlatformIdentity).where(
        PlatformIdentity.platform == "max", PlatformIdentity.subject == actor))
    if identity is None:
        raise PaymentConflict("Link required")
    user = await session.scalar(select(User).where(User.id == identity.user_id).with_for_update())
    if user is None or user.is_banned or not user.tg_id or user.tg_id <= 0:
        raise PaymentConflict("Unavailable")
    fingerprint = _digest(json.dumps([merchant.alias, merchant.terminal_hash, plan_key, price, str(expected), _digest(email) if email else None], separators=(",", ":")))
    existing = await session.scalar(select(CanonicalPayment).where(
        CanonicalPayment.user_id == user.id, CanonicalPayment.request_key == request_key))
    if existing:
        if existing.request_hash != fingerprint or existing.identity_id != identity.id:
            raise PaymentConflict("Request changed")
        return existing
    # Deliberately fail closed; legacy referral first-topup + percentage helpers
    # commit their own transactions and cannot be called from atomic settlement.
    if any((user.referrer_id, user.referrer_l2_id, user.referrer_l3_id)):
        raise PaymentConflict("Referral settlement not enabled")
    unresolved_review = await _has_review(session, user.id)
    if unresolved_review:
        raise PaymentConflict("Payment review required")
    active = await session.scalar(select(CanonicalPayment.id).where(
        CanonicalPayment.user_id == user.id, CanonicalPayment.state.in_(ACTIVE)))
    if active:
        raise PaymentConflict("Active invoice exists")
    plan = await session.scalar(select(PricePlan).where(PricePlan.key == plan_key).with_for_update())
    if not plan or not plan.is_active:
        raise PaymentConflict("Plan unavailable")
    canonical_price = Decimal(str(plan.price_rub)) * 100
    if canonical_price != price or _decimal(plan.credits) != expected or expected <= 0:
        raise PaymentConflict("Quote changed")
    row = CanonicalPayment(id=str(uuid4()), identity_id=identity.id, user_id=user.id,
                           provider="tbank", merchant=merchant.alias, terminal_hash=merchant.terminal_hash,
                           request_key=request_key, request_hash=fingerprint, plan_key=plan_key,
                           price_minor=price, credits=expected, state="pending", refunded_minor=0,
                           refunded_credits=Decimal(0), receipt_email=email)
    session.add(row)
    await session.flush()
    return row


async def claim_init(session: AsyncSession, invoice_id: str, merchant: Merchant) -> Order | None:
    row = await _locked(session, invoice_id)
    if row.state != "pending" or _order(row).merchant != merchant:
        return None
    user = await session.scalar(select(User).where(User.id == row.user_id).with_for_update())
    identity = await session.get(PlatformIdentity, row.identity_id)
    if user is None or user.is_banned or not user.tg_id or user.tg_id <= 0 or not identity or identity.user_id != user.id:
        row.state = "failed"
        row.receipt_email = None
        return None
    if any((user.referrer_id, user.referrer_l2_id, user.referrer_l3_id)) or await _has_review(session, user.id):
        row.state = "failed"
        row.receipt_email = None
        return None
    row.state = "creating"
    order = _order(row)
    row.receipt_email = None
    return order


def _verify(row: CanonicalPayment, proof: BankRead, *, allow_bind: bool) -> int:
    order = _order(row)
    if not isinstance(proof, BankRead) or (proof.merchant, proof.terminal_hash, proof.order_id, proof.currency) != (
            row.merchant, row.terminal_hash, order.order_id, "RUB"):
        raise PaymentConflict("Bank identity mismatch")
    external = _external(proof.external_id)
    if row.external_id is not None and row.external_id != external or row.external_id is None and not allow_bind:
        raise PaymentConflict("Bank payment mismatch")
    amount = _amount(proof.amount_minor)
    if proof.status in REFUND_REVIEW:
        if amount > row.price_minor:
            raise PaymentConflict("Refund amount mismatch")
    elif proof.status in REFUND:
        if not 0 <= amount < row.price_minor or (proof.status == "REFUNDED" and amount != 0):
            raise PaymentConflict("Refund amount mismatch")
    elif proof.status not in ("CONFIRMED", *FAILED, *PENDING) or amount != row.price_minor:
        raise PaymentConflict("Bank amount/status mismatch")
    return amount


async def record_init(session: AsyncSession, invoice_id: str, proof: BankRead | None, checkout_url: str | None = None) -> str:
    row = await _locked(session, invoice_id)
    if row.state != "creating":
        return row.state
    if proof is not None:
        # Even a CONFIRMED Init response is not a settlement read.
        _verify(row, proof, allow_bind=True)
        if proof.status not in PENDING:
            raise PaymentConflict("Unexpected Init status")
        row.external_id = proof.external_id
    row.checkout_url = checkout_url if proof is not None else None
    row.state = "awaiting" if proof else "unknown"
    row.reconcile_at = datetime.now(timezone.utc)
    await session.flush()
    return row.state


async def _wallet(session: AsyncSession, row: CanonicalPayment, tx: Transaction, delta: Decimal, kind: str) -> None:
    # Reuse exact Decimal arithmetic + row lock/CAS at legacy Float boundary.
    try:
        balance = await adjust_balance_in(session, user_id=row.user_id, column=User.credits, delta=delta)
    except AdmissionError as exc:
        raise PaymentConflict("Payment wallet unavailable") from exc
    session.add(CreditLedgerEntry(user_id=row.user_id, delta=float(delta), balance_after=float(balance),
                                  entry_type=kind, source_type="transaction", source_id=str(tx.id),
                                  note="Canonical acquiring reconciliation"))


async def _review(session: AsyncSession, row: CanonicalPayment, proof: BankRead, state: str) -> str:
    # Serialize with admission on user row. An older paid invoice may have a
    # later active invoice; preserve its ledger state and still persist review.
    await session.scalar(select(User.id).where(User.id == row.user_id).with_for_update())
    evidence = _digest(json.dumps([proof.merchant, proof.terminal_hash, proof.order_id,
                                  proof.external_id, proof.currency, proof.amount_minor,
                                  proof.status], separators=(",", ":")))
    await session.execute(insert(CanonicalPaymentNotice).values(
        invoice_id=row.id, state=state, amount_minor=proof.amount_minor, evidence_hash=evidence
    ).on_conflict_do_nothing(constraint="uq_canonical_payment_notice"))
    other_active = await session.scalar(select(CanonicalPayment.id).where(
        CanonicalPayment.user_id == row.user_id, CanonicalPayment.id != row.id,
        CanonicalPayment.state.in_(ACTIVE)).limit(1))
    if other_active is None:
        row.state = "review"
    row.checkout_url = None
    await session.flush()
    return "review"


async def reconcile(session: AsyncSession, invoice_id: str, proof: BankRead) -> str:
    row = await _locked(session, invoice_id)
    if row.state == "pending":
        raise PaymentConflict("Invoice not submitted")
    amount = _verify(row, proof, allow_bind=row.state in ("creating", "unknown"))
    if row.external_id is None:
        row.external_id = proof.external_id
        await session.flush()  # database-unique merchant scoped bank identity
    if row.state in ("failed", "refunded"):
        return row.state
    if proof.status in REFUND_REVIEW:
        return await _review(session, row, proof, proof.status)
    if row.state == "review" and proof.status != "REFUNDED":
        return row.state
    if proof.status == "CONFIRMED":
        if row.transaction_id is not None:
            return row.state
        user = await session.scalar(select(User).where(User.id == row.user_id).with_for_update())
        if user is None or any((user.referrer_id, user.referrer_l2_id, user.referrer_l3_id)):
            return await _review(session, row, proof, "CAPTURE_REVIEW")
        tx = Transaction(user_id=row.user_id, amount_rub=float(Decimal(row.price_minor) / 100),
                         credits=float(row.credits), provider=PaymentProvider.tbank,
                         external_id="canonical:" + row.id, status=TransactionStatus.paid,
                         provider_amount_minor=row.price_minor, provider_currency="rub",
                         refunded_amount_minor=0, refunded_credits=0)
        session.add(tx)
        await session.flush()
        await _wallet(session, row, tx, row.credits, "payment_credit")
        row.transaction_id = tx.id
        row.state = "paid"
    elif proof.status in REFUND:
        target = row.price_minor - amount
        if target <= row.refunded_minor:
            return row.state
        if row.transaction_id is None:
            # Final refund without capture evidence never grants credits; partial
            # refund before capture proof requires review, not guessed credit.
            if target == row.price_minor:
                row.refunded_minor = target
                row.state = "refunded"
            else:
                row.state = "review"
            row.checkout_url = None
            return row.state
        tx = await session.scalar(select(Transaction).where(Transaction.id == row.transaction_id).with_for_update())
        if not tx or tx.external_id != "canonical:" + row.id:
            raise PaymentConflict("Ledger identity mismatch")
        goal = row.credits if target == row.price_minor else (row.credits * target / row.price_minor).quantize(QUANTUM, rounding=ROUND_HALF_UP)
        delta = goal - row.refunded_credits
        if delta:
            await _wallet(session, row, tx, -delta, "payment_refund")
        session.add(PaymentRefundEvent(transaction_id=tx.id, cumulative_amount_minor=target,
                                       amount_minor=target-row.refunded_minor, currency="rub", credits_delta=-float(delta)))
        row.refunded_minor, row.refunded_credits = target, goal
        tx.refunded_amount_minor, tx.refunded_credits = target, float(goal)
        if target == row.price_minor:
            row.state, tx.status = "refunded", TransactionStatus.refunded
    elif proof.status in FAILED and row.transaction_id is None:
        row.state = "failed"
    elif proof.status in PENDING and row.transaction_id is None:
        row.state = "awaiting"
    if row.state not in ("pending", "creating", "awaiting"):
        row.checkout_url = None
    await session.flush()
    return row.state


async def run_init_once(factory, invoice_id: str, adapter: DemoAdapter, *, checkout_hosts: frozenset[str] = frozenset()) -> str:
    """Disabled/unmounted test runner. Never repeat an uncertain Init."""
    async with factory.begin() as s:
        order = await claim_init(s, invoice_id, adapter.merchant)
    if order is None:
        return "not_claimed"
    try:
        result = await adapter.init(order)
        proof = result.proof if isinstance(result, InitResult) else result
        checkout_url = safe_checkout(result.checkout_url, checkout_hosts) if isinstance(result, InitResult) else None
    except Exception:
        checkout_url = None
        proof = None
    async with factory.begin() as s:
        return await record_init(s, invoice_id, proof, checkout_url)


async def run_read_once(factory, invoice_id: str, adapter: DemoAdapter) -> str:
    async with factory.begin() as s:
        row = await _locked(s, invoice_id)
        order = _order(row)
        if row.state == "pending" or order.merchant != adapter.merchant:
            return "not_claimed"
    proof = await adapter.read(order)
    if proof is None:
        return "unknown"
    async with factory.begin() as s:
        return await reconcile(s, invoice_id, proof)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PaymentConflict("Duplicate callback field")
        result[key] = value
    return result


async def receive_notice(session: AsyncSession, *, body: bytes, merchant: Merchant, password: str) -> bool:
    """Authenticated wake only; no external ID adoption, credit or refund."""
    if not password or not 1 <= len(body) <= 32768:
        raise PaymentConflict("Invalid callback")
    try:
        data = json.loads(body, object_pairs_hook=_unique_pairs)
        if not isinstance(data, dict) or "Password" in data:
            raise PaymentConflict("Invalid callback")
        signature = data.get("Token")
        terminal = data.get("TerminalKey")
        if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
                or not isinstance(terminal, str) or _digest(terminal) != merchant.terminal_hash
                or not hmac.compare_digest(signature, make_token(data, password))):
            raise PaymentConflict("Unverified callback")
        if data.get("Success") is not True or str(data.get("ErrorCode")) != "0":
            raise PaymentConflict("Unverified callback")
        order_id = data["OrderId"]
        if not isinstance(order_id, str) or not re.fullmatch(r"[0-9a-f]{32}", order_id):
            raise PaymentConflict("Invalid order")
        external = data["PaymentId"]
        if type(external) is int:
            external = str(external)
        amount = data["Amount"]
        if isinstance(amount, str) and re.fullmatch(r"0|[1-9][0-9]{0,12}", amount):
            amount = int(amount)
        proof = BankRead(merchant.alias, merchant.terminal_hash, order_id, _external(external),
                         "RUB" if data.get("Currency", "RUB") in ("RUB", "643", 643) else "",
                         amount, data["Status"])
        row = await _locked(session, str(UUID(hex=order_id)))
        if row.state == "pending":
            raise PaymentConflict("Unsubmitted invoice")
        if proof.status in REFUND_REVIEW:
            raise PaymentConflict("Invalid callback status")
        if proof.status in REFUND:
            # Callback amount is not cumulative settlement evidence.
            if _amount(proof.amount_minor) > row.price_minor:
                raise PaymentConflict("Refund amount mismatch")
            _verify(row, BankRead(proof.merchant, proof.terminal_hash, proof.order_id,
                                 proof.external_id, proof.currency, proof.amount_minor,
                                 "REFUND_REVIEW"), allow_bind=True)
        else:
            _verify(row, proof, allow_bind=True)
    except (ValueError, KeyError, TypeError, RecursionError, UnicodeError) as exc:
        raise PaymentConflict("Invalid callback") from exc
    stmt = insert(CanonicalPaymentNotice).values(invoice_id=row.id, state=proof.status,
            amount_minor=proof.amount_minor, evidence_hash=hashlib.sha256(body).hexdigest()).on_conflict_do_nothing(
                constraint="uq_canonical_payment_notice").returning(CanonicalPaymentNotice.id)
    if await session.scalar(stmt):
        # Never shorten creation lease; the Init worker owns the write.
        if row.state != "creating":
            row.reconcile_at = datetime.now(timezone.utc)
        return True
    return False
