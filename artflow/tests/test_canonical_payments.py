"""Isolated PostgreSQL tests: fake acquiring only, no real provider/network."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.canonical_payment_models import CanonicalPayment, CanonicalPaymentNotice
from db.canonical_payments import (
    BankRead,
    Merchant,
    PaymentConflict,
    admit,
    receive_notice,
    run_init_once,
    run_read_once,
)
from db.models import (
    Base,
    CreditLedgerEntry,
    PaymentRefundEvent,
    PlatformIdentity,
    PricePlan,
    Transaction,
    User,
)
from payments.tbank import make_token

A = Merchant("demo-a", sha256(b"fake-terminal-a").hexdigest())
B = Merchant("demo-b", sha256(b"fake-terminal-b").hexdigest())


@pytest_asyncio.fixture
async def sessions():
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Canonical payment fixture requires dedicated local test DB")
    url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = "canonical_payment_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
                User.__table__, PlatformIdentity.__table__, PricePlan.__table__,
                Transaction.__table__, CreditLedgerEntry.__table__, PaymentRefundEvent.__table__,
            ]))
            migration = importlib.import_module("db.migrations.versions.068_canonical_payments")
            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
            await conn.run_sync(upgrade)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as s:
            s.add_all([User(id=i, tg_id=i+100, referral_code=f"fixture{i}", credits=1.25) for i in range(1, 5)])
            await s.flush()
            s.add_all([PlatformIdentity(id=str(uuid4()), platform="max", subject=i+1000, user_id=i) for i in range(1, 5)])
            (await s.get(User, 4)).referrer_id = 1
            s.add(PricePlan(key="fixture", label="Fixture", credits=3.333333, price_rub=10, is_active=True))
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def _admit(factory, actor=1001, merchant=A, key="key-a", credits=Decimal("3.333333")):
    async with factory.begin() as s:
        row = await admit(s, actor=actor, merchant=merchant, plan_key="fixture",
                          request_key=key, expected_price_minor=1000, expected_credits=credits)
        return row.id


class Fake:
    def __init__(self, merchant=A, *, unknown=False):
        self.merchant = merchant
        self.init_calls = 0
        self.unknown = unknown
        self.state = "CONFIRMED"
        self.amount = 1000
        self.mutate = {}

    def proof(self, order, state):
        return replace(BankRead(self.merchant.alias, self.merchant.terminal_hash, order.order_id,
                                "42", "RUB", self.amount, state), **self.mutate)

    async def init(self, order):
        self.init_calls += 1
        await asyncio.sleep(.01)
        return None if self.unknown else self.proof(order, "NEW")

    async def read(self, order):
        return self.proof(order, self.state)


@pytest.mark.asyncio
async def test_exact_once_concurrent_init_and_capture(sessions):
    ids = await asyncio.gather(_admit(sessions), _admit(sessions))
    assert ids[0] == ids[1]
    invoice = ids[0]
    with pytest.raises(PaymentConflict):
        await _admit(sessions, key="other")
    with pytest.raises(PaymentConflict):
        await _admit(sessions, credits=Decimal("3"))
    adapter = Fake()
    assert sorted(await asyncio.gather(*[run_init_once(sessions, invoice, adapter) for _ in range(2)])) == ["awaiting", "not_claimed"]
    assert adapter.init_calls == 1
    assert await asyncio.gather(*[run_read_once(sessions, invoice, adapter) for _ in range(2)]) == ["paid", "paid"]
    async with sessions() as s:
        assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("4.583333")
        rows = (await s.scalars(select(Transaction))).all()
        assert len(rows) == 1 and rows[0].external_id == "canonical:"+invoice
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 1


@pytest.mark.asyncio
async def test_merchant_collision_and_unknown_no_second_init(sessions):
    one, two = await _admit(sessions), await _admit(sessions, 1002, B)
    first, second = Fake(unknown=True), Fake(B)
    assert await run_init_once(sessions, one, first) == "unknown"
    assert await run_init_once(sessions, one, first) == "not_claimed"
    assert first.init_calls == 1
    assert await run_init_once(sessions, two, second) == "awaiting"
    assert await run_read_once(sessions, one, first) == "paid"
    assert await run_read_once(sessions, two, second) == "paid"
    async with sessions() as s:
        rows = (await s.scalars(select(CanonicalPayment))).all()
        assert len(rows) == 2 and {r.external_id for r in rows} == {"42"}
        assert {r.merchant for r in rows} == {A.alias, B.alias}
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 2


@pytest.mark.asyncio
async def test_invalid_receipts_callback_wake_and_referrals_fail_closed(sessions):
    with pytest.raises(PaymentConflict, match="Referral"):
        await _admit(sessions, 1004)
    invoice = await _admit(sessions)
    adapter = Fake()
    await run_init_once(sessions, invoice, adapter)
    for mutation in ({"merchant": "demo-other"}, {"terminal_hash": B.terminal_hash},
                     {"external_id": "43"}, {"order_id": uuid4().hex}, {"amount_minor": 999},
                     {"currency": "USD"}):
        adapter.mutate = mutation
        with pytest.raises(PaymentConflict):
            await run_read_once(sessions, invoice, adapter)
    data = {"TerminalKey": "fake-terminal-a", "OrderId": invoice.replace("-", ""), "PaymentId": "42",
            "Status": "CONFIRMED", "Amount": 1000, "Success": True, "ErrorCode": "0"}
    data["Token"] = make_token(data, "fixture-password")
    body = json.dumps(data).encode()
    async with sessions.begin() as s:
        with pytest.raises(PaymentConflict):
            await receive_notice(s, body=body, merchant=A, password="wrong")
        assert await receive_notice(s, body=body, merchant=A, password="fixture-password")
        assert not await receive_notice(s, body=body, merchant=A, password="fixture-password")
        assert (await s.get(CanonicalPayment, invoice)).state == "awaiting"
        assert not (await s.scalars(select(CreditLedgerEntry))).all()
        assert len((await s.scalars(select(CanonicalPaymentNotice))).all()) == 1


@pytest.mark.asyncio
async def test_cumulative_refund_out_of_order_exactly_once(sessions):
    invoice = await _admit(sessions)
    adapter = Fake()
    await run_init_once(sessions, invoice, adapter)
    await run_read_once(sessions, invoice, adapter)
    adapter.state, adapter.amount = "PARTIAL_REFUNDED", 667
    await asyncio.gather(run_read_once(sessions, invoice, adapter), run_read_once(sessions, invoice, adapter))
    adapter.amount = 800  # stale, lower cumulative refund
    await run_read_once(sessions, invoice, adapter)
    adapter.state, adapter.amount = "REFUNDED", 0
    await asyncio.gather(run_read_once(sessions, invoice, adapter), run_read_once(sessions, invoice, adapter))
    adapter.state, adapter.amount = "CONFIRMED", 1000
    assert await run_read_once(sessions, invoice, adapter) == "refunded"
    async with sessions() as s:
        assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("1.25")
        row = await s.get(CanonicalPayment, invoice)
        assert row.refunded_minor == 1000 and row.refunded_credits == Decimal("3.333333")
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 3
        assert len((await s.scalars(select(PaymentRefundEvent))).all()) == 2


@pytest.mark.asyncio
async def test_partial_refund_before_capture_never_guesses(sessions):
    invoice = await _admit(sessions)
    adapter = Fake()
    await run_init_once(sessions, invoice, adapter)
    adapter.state, adapter.amount = "PARTIAL_REFUNDED", 500
    assert await run_read_once(sessions, invoice, adapter) == "review"
    adapter.state, adapter.amount = "CONFIRMED", 1000
    assert await run_read_once(sessions, invoice, adapter) == "review"
    adapter.state, adapter.amount = "REFUNDED", 0
    assert await run_read_once(sessions, invoice, adapter) == "refunded"
    async with sessions() as s:
        assert not (await s.scalars(select(CreditLedgerEntry))).all()
        assert not (await s.scalars(select(Transaction))).all()


@pytest.mark.asyncio
async def test_same_terminal_alias_cannot_credit_same_external_payment(sessions):
    from sqlalchemy.exc import IntegrityError
    alias = Merchant("demo-alias", A.terminal_hash)
    one, two = await _admit(sessions), await _admit(sessions, 1002, alias)
    first, duplicate = Fake(), Fake(alias, unknown=True)
    await run_init_once(sessions, one, first)
    await run_init_once(sessions, two, duplicate)
    await run_read_once(sessions, one, first)
    with pytest.raises(IntegrityError):
        await run_read_once(sessions, two, duplicate)
    async with sessions() as s:
        assert Decimal(str((await s.get(User, 2)).credits)) == Decimal("1.25")
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 1


@pytest.mark.asyncio
async def test_capture_rolls_back_ledger_transaction_and_wallet_together(sessions, monkeypatch):
    from db import canonical_payments
    invoice = await _admit(sessions)
    adapter = Fake()
    await run_init_once(sessions, invoice, adapter)
    original = canonical_payments._wallet

    async def crash(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("fixture crash")

    monkeypatch.setattr(canonical_payments, "_wallet", crash)
    with pytest.raises(RuntimeError, match="fixture crash"):
        await run_read_once(sessions, invoice, adapter)
    async with sessions() as s:
        assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("1.25")
        assert (await s.get(CanonicalPayment, invoice)).state == "awaiting"
        assert not (await s.scalars(select(Transaction))).all()
        assert not (await s.scalars(select(CreditLedgerEntry))).all()
    monkeypatch.setattr(canonical_payments, "_wallet", original)
    assert await run_read_once(sessions, invoice, adapter) == "paid"
