"""One-shot synthetic-only worker proving crash-safe canonical payment lifecycle.

Never imported/mounted by runtime or scheduled in production. Exact mock HTTP
transport and dedicated local PostgreSQL schema are required. No network-capable
adapter, local legacy ledger, or manual payment path.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from db.canonical_payment_models import CanonicalPayment
from db.canonical_payments import (
    InitResult,
    Order,
    PaymentConflict,
    _locked,
    _order,
    claim_init,
    reconcile,
    record_init,
    safe_checkout,
)
from payments.canonical_tbank_demo import CHECKOUT_HOSTS, DemoTBankAdapter

_ACTIVE_READ = ("creating", "unknown", "awaiting")
_NOTICE_READ = ("paid", "review")


@dataclass(frozen=True)
class SyntheticWorkerPolicy:
    init_grace_seconds: int
    read_lease_seconds: int
    pending_retry_seconds: int
    unknown_retry_seconds: int

    def __post_init__(self):
        if any(type(x) is not int or not 1 <= x <= 3600 for x in (
            self.init_grace_seconds, self.read_lease_seconds,
            self.pending_retry_seconds, self.unknown_retry_seconds,
        )):
            raise ValueError("Invalid synthetic worker policy")


@dataclass(frozen=True)
class WorkClaim:
    order: Order
    operation: str
    lease_at: datetime


@dataclass(frozen=True)
class WorkerResult:
    invoice_id: str | None
    disposition: str


class SyntheticDemoWorker:
    def __init__(self, factory, adapter: DemoTBankAdapter, policy: SyntheticWorkerPolicy):
        if type(adapter) is not DemoTBankAdapter or not adapter.synthetic_transport:
            raise PaymentConflict("Synthetic bank transport required")
        if not isinstance(factory, async_sessionmaker):
            raise PaymentConflict("Synthetic database fixture required")
        engine = factory.kw.get("bind")
        if (not isinstance(engine, AsyncEngine) or engine.dialect.name != "postgresql"
                or engine.url.host not in ("127.0.0.1", "localhost", "::1")
                or engine.url.database not in ("fixture", "apix_session_migration_test")):
            raise PaymentConflict("Synthetic database fixture required")
        self.factory, self.adapter, self.policy = factory, adapter, policy

    async def _claim(self) -> WorkClaim | WorkerResult | None:
        now = datetime.now(timezone.utc)
        async with self.factory.begin() as s:
            # Even a local database name is insufficient: never use public or
            # application schema. The PG tests create a unique fixture schema.
            schema = await s.scalar(text("select current_schema()"))
            if not isinstance(schema, str) or not re.fullmatch(r"canonical_payment_[0-9a-f]{32}", schema):
                raise PaymentConflict("Synthetic database schema required")
            row = await s.scalar(select(CanonicalPayment).where(
                CanonicalPayment.merchant == self.adapter.merchant.alias,
                CanonicalPayment.terminal_hash == self.adapter.merchant.terminal_hash,
                or_(
                    CanonicalPayment.state == "pending",
                    and_(CanonicalPayment.state.in_(_ACTIVE_READ),
                         or_(CanonicalPayment.reconcile_at.is_(None), CanonicalPayment.reconcile_at <= now)),
                    and_(CanonicalPayment.state.in_(_NOTICE_READ), CanonicalPayment.reconcile_at <= now),
                ),
            ).order_by(CanonicalPayment.reconcile_at.asc().nulls_first(), CanonicalPayment.created_at,
                       CanonicalPayment.id).limit(1).with_for_update(skip_locked=True))
            if row is None:
                return None
            if row.state == "pending":
                order = await claim_init(s, row.id, self.adapter.merchant)
                if order is None:
                    return WorkerResult(row.id, "not_claimed")
                # Commit this lease with creating state and cleared receipt email
                # BEFORE the one possible transport call. Crash means read only.
                lease = now + timedelta(seconds=self.policy.init_grace_seconds)
                row.reconcile_at = lease
                return WorkClaim(order, "init", lease)
            lease = now + timedelta(seconds=self.policy.read_lease_seconds)
            row.reconcile_at = lease
            return WorkClaim(_order(row), "read", lease)

    async def _init(self, claim: WorkClaim) -> WorkerResult:
        # No DB transaction around provider transport. Cancellation or crash
        # deliberately leaves durable creating state for read-only recovery.
        try:
            result = await self.adapter.init(claim.order)
            proof = result.proof if isinstance(result, InitResult) else result
            url = safe_checkout(result.checkout_url, CHECKOUT_HOSTS) if isinstance(result, InitResult) else None
        except Exception:
            proof, url = None, None
        try:
            async with self.factory.begin() as s:
                state = await record_init(s, claim.order.invoice_id, proof, url)
        except (PaymentConflict, IntegrityError):
            return WorkerResult(claim.order.invoice_id, "held")
        return WorkerResult(claim.order.invoice_id, state)

    async def _read(self, claim: WorkClaim) -> WorkerResult:
        try:
            proof = await self.adapter.read(claim.order)
        except Exception:
            proof = None
        try:
            async with self.factory.begin() as s:
                row = await _locked(s, claim.order.invoice_id)
                state = await reconcile(s, row.id, proof) if proof is not None else "unknown"
                # A newer signed callback or concurrent read lease may have
                # changed reconcile_at. Never erase that durable wake/lease.
                if row.reconcile_at == claim.lease_at:
                    now = datetime.now(timezone.utc)
                    if proof is None:
                        row.reconcile_at = now + timedelta(seconds=self.policy.unknown_retry_seconds)
                    elif state in _ACTIVE_READ:
                        row.reconcile_at = now + timedelta(seconds=self.policy.pending_retry_seconds)
                    else:
                        row.reconcile_at = None
        except (PaymentConflict, IntegrityError):
            # Leave the committed read lease to expire. Unknown proof is never
            # converted to failure, credit, refund or another Init.
            return WorkerResult(claim.order.invoice_id, "held")
        return WorkerResult(claim.order.invoice_id, state)

    async def run_once(self) -> WorkerResult:
        """At most one claimed invoice; caller controls all scheduling."""
        claim = await self._claim()
        if claim is None:
            return WorkerResult(None, "idle")
        if isinstance(claim, WorkerResult):
            return claim
        return await (self._init(claim) if claim.operation == "init" else self._read(claim))
