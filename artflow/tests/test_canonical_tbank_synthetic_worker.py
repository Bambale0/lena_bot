"""Dedicated PostgreSQL + mock HTTP, never bank/merchant/production access."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_canonical_payments import sessions  # noqa: F401

from db.canonical_payment_models import CanonicalPayment, CanonicalPaymentNotice
from db.canonical_payments import Merchant, PaymentConflict, admit, receive_notice
from db.models import CreditLedgerEntry, PaymentRefundEvent, Transaction, User
from payments.canonical_tbank_demo import DemoTBankAdapter, ReviewedDemoConfig
from payments.canonical_tbank_synthetic_worker import SyntheticDemoWorker, SyntheticWorkerPolicy
from payments.tbank import make_token

CONFIG = ReviewedDemoConfig(
    Merchant("demo-worker", sha256(b"worker-fixtureDEMO").hexdigest()),
    "worker-fixtureDEMO", "fixture-password", "https://fixture.invalid/webhook/canonical-tbank",
    "usn_income", "none", "service", "Fixture credits", operator_reviewed=True,
)
POLICY = SyntheticWorkerPolicy(30, 30, 10, 15)


async def invoice(factory, actor=1001, key="worker-fixture"):
    async with factory.begin() as s:
        row = await admit(s, actor=actor, merchant=CONFIG.merchant, plan_key="fixture",
                          request_key=key, expected_price_minor=1000,
                          expected_credits=Decimal("3.333333"), receipt_email="fixture@example.test")
        return row.id


async def expire(factory, invoice_id):
    async with factory.begin() as s:
        row = await s.get(CanonicalPayment, invoice_id)
        row.reconcile_at = datetime.now(timezone.utc) - timedelta(seconds=1)


def envelope(invoice_id):
    return {"Success": True, "ErrorCode": "0", "TerminalKey": CONFIG.terminal,
            "OrderId": invoice_id.replace("-", "")}


def payment(status="CONFIRMED", amount=1000, external="42"):
    return {"PaymentId": external, "Amount": amount, "Status": status}


def make_worker(factory, handler):
    transport = httpx.MockTransport(handler)
    return SyntheticDemoWorker(factory, DemoTBankAdapter(CONFIG, transport=transport), POLICY)


def request_body(request):
    assert request.method == "POST" and request.url.host == "securepay.tinkoff.ru"
    body = json.loads(request.content)
    assert body["Token"] == make_token(body, CONFIG.password)
    assert body["TerminalKey"] == CONFIG.terminal
    return body


async def wake(factory, invoice_id, status, amount=1000, external="42", *, tamper=False):
    data = {**envelope(invoice_id), **payment(status, amount, external)}
    data["Token"] = make_token(data, CONFIG.password)
    if tamper:
        data["Amount"] += 1
    async with factory.begin() as s:
        return await receive_notice(s, body=json.dumps(data).encode(), merchant=CONFIG.merchant,
                                    password=CONFIG.password)


def test_refuse_real_transport_or_nonfixture_db():
    # Constructors only; no connection and no network.
    fake_db = async_sessionmaker(create_async_engine("postgresql+asyncpg://fixture@127.0.0.1/fixture"))
    with pytest.raises(PaymentConflict, match="Synthetic bank transport"):
        SyntheticDemoWorker(fake_db, DemoTBankAdapter(CONFIG), POLICY)
    adapter = DemoTBankAdapter(CONFIG, transport=httpx.MockTransport(lambda req: pytest.fail("No network")))
    nonfixture = async_sessionmaker(create_async_engine("postgresql+asyncpg://fixture@127.0.0.1/not-fixture"))
    with pytest.raises(PaymentConflict, match="Synthetic database"):
        SyntheticDemoWorker(nonfixture, adapter, POLICY)
    with pytest.raises(ValueError):
        SyntheticWorkerPolicy(0, 30, 10, 15)


@pytest.mark.asyncio
async def test_refuse_nonfixture_schema_before_querying_invoices(sessions):  # noqa:F811
    original = sessions.kw["bind"]
    engine = create_async_engine(original.url, connect_args={"server_settings": {"search_path": "public"}})
    try:
        worker = make_worker(async_sessionmaker(engine), lambda req: pytest.fail("No network"))
        with pytest.raises(PaymentConflict, match="Synthetic database schema"):
            await worker.run_once()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_racing_workers_lost_init_and_restart_get_only(sessions):  # noqa:F811
    inv = await invoice(sessions)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def transport(request):
        body = request_body(request)
        method = request.url.path
        calls.append(method)
        if method == "/v2/Init":
            assert body["OrderId"] == inv.replace("-", "") and body["Amount"] == 1000
            assert body["Receipt"]["Email"] == "fixture@example.test"
            async with sessions() as s:
                row = await s.get(CanonicalPayment, inv)
                assert row.state == "creating" and row.receipt_email is None
                assert row.reconcile_at > datetime.now(timezone.utc)
            entered.set()
            await release.wait()
            raise httpx.ReadTimeout("Lost fixture response")
        if method == "/v2/CheckOrder":
            assert body["OrderId"] == inv.replace("-", "")
            return httpx.Response(200, json={**envelope(inv), "Payments": [payment()]})
        assert method == "/v2/GetState" and body["PaymentId"] == "42"
        return httpx.Response(200, json={**envelope(inv), **payment()})

    one, two = make_worker(sessions, transport), make_worker(sessions, transport)
    task = asyncio.create_task(one.run_once())
    await asyncio.wait_for(entered.wait(), 10)
    try:
        assert (await two.run_once()).disposition == "idle"
        assert calls == ["/v2/Init"]
    finally:
        release.set()
    assert (await task).disposition == "unknown"
    # New worker process identity; stored invoice + claim, no local request cache.
    restarted = make_worker(sessions, transport)
    assert (await restarted.run_once()).disposition == "paid"
    assert (await restarted.run_once()).disposition == "idle"
    assert calls == ["/v2/Init", "/v2/CheckOrder", "/v2/GetState"]
    async with sessions() as s:
        row = await s.get(CanonicalPayment, inv)
        assert row.external_id == "42" and row.reconcile_at is None
        assert (await s.get(User, 1)).credits == 4.583333
        assert len((await s.scalars(select(Transaction))).all()) == 1
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 1


@pytest.mark.asyncio
async def test_crash_after_committed_claim_absence_pending_and_callback_wake(sessions):  # noqa:F811
    inv = await invoice(sessions)
    calls = []
    check_count = 0
    confirmed = False

    async def transport(request):
        nonlocal check_count
        body = request_body(request)
        method = request.url.path
        calls.append(method)
        if method == "/v2/Init":
            # Simulate process cancellation after transport may have accepted,
            # before record_init. BaseException propagates, claim is durable.
            raise asyncio.CancelledError
        if method == "/v2/CheckOrder":
            check_count += 1
            if check_count == 1:
                return httpx.Response(200, json={**envelope(inv), "Success": False, "ErrorCode": "335"})
            return httpx.Response(200, json={**envelope(inv), "Payments": [payment("FORM_SHOWED")]})
        assert method == "/v2/GetState" and body["PaymentId"] == "42"
        return httpx.Response(200, json={**envelope(inv), **payment("CONFIRMED" if confirmed else "FORM_SHOWED")})

    with pytest.raises(asyncio.CancelledError):
        await make_worker(sessions, transport).run_once()
    worker = make_worker(sessions, transport)
    assert (await worker.run_once()).disposition == "idle"
    await expire(sessions, inv)
    assert (await worker.run_once()).disposition == "unknown"
    assert (await worker.run_once()).disposition == "idle"
    await expire(sessions, inv)
    assert (await worker.run_once()).disposition == "awaiting"
    assert (await worker.run_once()).disposition == "idle"
    with pytest.raises(PaymentConflict):
        await wake(sessions, inv, "CONFIRMED", tamper=True)
    assert await wake(sessions, inv, "CONFIRMED")
    assert not await wake(sessions, inv, "CONFIRMED")
    async with sessions() as s:
        assert not (await s.scalars(select(CreditLedgerEntry))).all()
    confirmed = True
    assert (await worker.run_once()).disposition == "paid"
    assert calls == ["/v2/Init", "/v2/CheckOrder", "/v2/CheckOrder", "/v2/GetState", "/v2/GetState"]
    async with sessions() as s:
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 1


@pytest.mark.asyncio
async def test_crash_before_transport_stored_claim_never_reinitialized(sessions):  # noqa:F811
    inv = await invoice(sessions)
    calls = []

    async def transport(request):
        request_body(request)
        calls.append(request.url.path)
        assert request.url.path == "/v2/CheckOrder"
        return httpx.Response(200, json={**envelope(inv), "Success": False, "ErrorCode": "335"})

    claim = await make_worker(sessions, transport)._claim()
    assert claim.order.invoice_id == inv and claim.operation == "init"
    # Worker dies before sending; absence is still not proof it is safe to
    # issue a new Init because the original process outcome is unknowable.
    assert not calls
    restarted = make_worker(sessions, transport)
    assert (await restarted.run_once()).disposition == "idle"
    await expire(sessions, inv)
    assert (await restarted.run_once()).disposition == "unknown"
    assert (await restarted.run_once()).disposition == "idle"
    assert calls == ["/v2/CheckOrder"]
    with pytest.raises(PaymentConflict):
        await invoice(sessions, key="another")
    async with sessions() as s:
        row = await s.get(CanonicalPayment, inv)
        assert row.state == "creating" and row.external_id is None and row.receipt_email is None
        assert not (await s.scalars(select(CreditLedgerEntry))).all()


@pytest.mark.asyncio
async def test_callback_during_read_race_keeps_one_capture(sessions):  # noqa:F811
    inv = await invoice(sessions)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    reads = 0

    async def transport(request):
        nonlocal reads
        request_body(request)
        method = request.url.path
        calls.append(method)
        if method == "/v2/Init":
            return httpx.Response(200, json={**envelope(inv), **payment("NEW"),
                                             "PaymentURL": "https://securepayments.tinkoff.ru/fixture"})
        assert method == "/v2/GetState"
        reads += 1
        if reads == 1:
            entered.set()
            await release.wait()
        return httpx.Response(200, json={**envelope(inv), **payment()})

    one, two = make_worker(sessions, transport), make_worker(sessions, transport)
    assert (await one.run_once()).disposition == "awaiting"
    task = asyncio.create_task(one.run_once())
    await asyncio.wait_for(entered.wait(), 10)
    try:
        assert await wake(sessions, inv, "CONFIRMED")
        # Callback wakes the durable read; another worker may read safely.
        assert (await two.run_once()).disposition == "paid"
    finally:
        release.set()
    assert (await task).disposition == "paid"
    assert (await two.run_once()).disposition == "idle"
    assert calls == ["/v2/Init", "/v2/GetState", "/v2/GetState"]
    async with sessions() as s:
        assert len((await s.scalars(select(Transaction))).all()) == 1
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 1
        assert (await s.get(CanonicalPayment, inv)).reconcile_at is None


@pytest.mark.asyncio
async def test_refund_reviews_wake_once_never_infer_credit_or_refund(sessions):  # noqa:F811
    inv = await invoice(sessions)
    calls = []
    status, amount = "CONFIRMED", 1000

    async def transport(request):
        request_body(request)
        method = request.url.path
        calls.append(method)
        if method == "/v2/Init":
            return httpx.Response(200, json={**envelope(inv), **payment("NEW")})
        assert method == "/v2/GetState"
        return httpx.Response(200, json={**envelope(inv), **payment(status, amount)})

    worker = make_worker(sessions, transport)
    assert (await worker.run_once()).disposition == "awaiting"
    assert (await worker.run_once()).disposition == "paid"
    assert (await worker.run_once()).disposition == "idle"
    for status, amount in (("PARTIAL_REFUNDED", 500), ("REFUNDED", 0)):
        assert await wake(sessions, inv, status, amount)
        assert not await wake(sessions, inv, status, amount)
        assert (await make_worker(sessions, transport).run_once()).disposition == "review"
        assert (await worker.run_once()).disposition == "idle"
    assert calls == ["/v2/Init", "/v2/GetState", "/v2/GetState", "/v2/GetState"]
    async with sessions() as s:
        row = await s.get(CanonicalPayment, inv)
        assert row.refunded_minor == 0 and row.state == "review"
        notices = (await s.scalars(select(CanonicalPaymentNotice).where(
            CanonicalPaymentNotice.invoice_id == inv))).all()
        assert {n.state for n in notices} == {"PARTIAL_REFUNDED", "REFUNDED", "PARTIAL_REFUND_REVIEW", "REFUND_REVIEW"}
        assert len(notices) == 4
        assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 1
        assert not (await s.scalars(select(PaymentRefundEvent))).all()
        assert (await s.get(User, 1)).credits == 4.583333
    with pytest.raises(PaymentConflict):
        await invoice(sessions, key="later-fixture")


@pytest.mark.asyncio
async def test_referral_and_max_only_no_submission(sessions):  # noqa:F811
    with pytest.raises(PaymentConflict):
        await invoice(sessions, actor=1004)
    async with sessions.begin() as s:
        (await s.get(User, 2)).tg_id = None
    with pytest.raises(PaymentConflict):
        await invoice(sessions, actor=1002)
    inv = await invoice(sessions)
    async with sessions.begin() as s:
        (await s.get(User, 1)).referrer_id = 3
    worker = make_worker(sessions, lambda req: pytest.fail("No Init for ineligible user"))
    assert (await worker.run_once()).disposition == "not_claimed"
    assert (await worker.run_once()).disposition == "idle"
    async with sessions() as s:
        row = await s.get(CanonicalPayment, inv)
        assert row.state == "failed" and row.receipt_email is None and row.external_id is None
        assert not (await s.scalars(select(CreditLedgerEntry))).all()


@pytest.mark.asyncio
async def test_referral_changed_after_accepted_init_manual_liability(sessions):  # noqa:F811
    inv = await invoice(sessions)
    calls = []

    async def transport(request):
        request_body(request)
        calls.append(request.url.path)
        if request.url.path == "/v2/Init":
            return httpx.Response(200, json={**envelope(inv), **payment("NEW")})
        assert request.url.path == "/v2/GetState"
        return httpx.Response(200, json={**envelope(inv), **payment("CONFIRMED")})

    worker = make_worker(sessions, transport)
    assert (await worker.run_once()).disposition == "awaiting"
    async with sessions.begin() as s:
        (await s.get(User, 1)).referrer_id = 3
    assert (await worker.run_once()).disposition == "review"
    assert (await worker.run_once()).disposition == "idle"
    assert calls == ["/v2/Init", "/v2/GetState"]
    async with sessions() as s:
        row = await s.get(CanonicalPayment, inv)
        assert row.external_id == "42" and row.state == "review" and row.transaction_id is None
        notices = (await s.scalars(select(CanonicalPaymentNotice).where(
            CanonicalPaymentNotice.invoice_id == inv))).all()
        assert len(notices) == 1 and notices[0].state == "CAPTURE_REVIEW"
        assert not (await s.scalars(select(Transaction))).all()
        assert not (await s.scalars(select(CreditLedgerEntry))).all()
        assert not (await s.scalars(select(PaymentRefundEvent))).all()
