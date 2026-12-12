from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core import telegram_update_inbox as inbox
from db.models import TelegramUpdateInbox


@pytest.fixture
async def inbox_store(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'inbox.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(TelegramUpdateInbox.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(inbox, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


async def _row(factory, bot_name: str, update_id: int):
    async with factory() as session:
        result = await session.execute(
            select(TelegramUpdateInbox).where(
                TelegramUpdateInbox.bot_name == bot_name,
                TelegramUpdateInbox.update_id == update_id,
            )
        )
        return result.scalar_one_or_none()


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_per_bot_and_update_id(inbox_store):
    payload = {"update_id": 41, "message": {"text": "/start"}}
    assert await inbox.enqueue_telegram_update(bot_name="apix", update_id=41, payload=payload)
    assert not await inbox.enqueue_telegram_update(bot_name="apix", update_id=41, payload=payload)
    assert await inbox.enqueue_telegram_update(bot_name="another-bot", update_id=41, payload=payload)


@pytest.mark.asyncio
async def test_worker_resumes_pending_update_and_records_completion(inbox_store):
    await inbox.enqueue_telegram_update(bot_name="apix", update_id=42, payload={"update_id": 42})
    stop = asyncio.Event()
    dispatched = []

    async def dispatch(payload):
        dispatched.append(payload["update_id"])
        stop.set()
        return "completed", None

    await inbox.run_telegram_update_worker(stop, bot_name="apix", dispatch=dispatch, poll_seconds=0.01)

    row = await _row(inbox_store, "apix", 42)
    assert dispatched == [42]
    assert row.status == "completed"
    assert row.attempts == 1
    assert row.finished_at is not None
    assert row.payload == {}


@pytest.mark.asyncio
async def test_failure_after_external_submit_is_unknown_and_never_replayed(inbox_store):
    await inbox.enqueue_telegram_update(bot_name="apix", update_id=43, payload={"update_id": 43})
    calls = 0

    async def dispatch(_payload):
        nonlocal calls
        calls += 1
        raise RuntimeError("provider accepted but response was lost")

    assert await inbox.process_saved_telegram_update(bot_name="apix", update_id=43, dispatch=dispatch)
    row = await _row(inbox_store, "apix", 43)
    assert row.status == "unknown"
    assert row.last_error_code == "runtimeerror"
    assert row.payload == {}
    assert not await inbox.enqueue_telegram_update(bot_name="apix", update_id=43, payload={"update_id": 43})
    assert not await inbox.process_saved_telegram_update(bot_name="apix", update_id=43, dispatch=dispatch)
    assert calls == 1


@pytest.mark.asyncio
async def test_terminal_telegram_error_is_visible_in_journal(inbox_store):
    await inbox.enqueue_telegram_update(bot_name="apix", update_id=44, payload={"update_id": 44})

    async def dispatch(_payload):
        return "failed", "telegram_forbidden"

    assert await inbox.process_saved_telegram_update(bot_name="apix", update_id=44, dispatch=dispatch)
    row = await _row(inbox_store, "apix", 44)
    assert row.status == "failed"
    assert row.last_error_code == "telegram_forbidden"


@pytest.mark.asyncio
async def test_expired_processing_update_becomes_unknown_not_replayed(inbox_store):
    await inbox.enqueue_telegram_update(bot_name="apix", update_id=45, payload={"update_id": 45})
    assert await inbox.claim_pending_telegram_update(bot_name="apix", update_id=45)
    async with inbox_store() as session:
        await session.execute(
            update(TelegramUpdateInbox)
            .where(TelegramUpdateInbox.bot_name == "apix", TelegramUpdateInbox.update_id == 45)
            .values(lease_until=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await session.commit()

    assert await inbox.recover_interrupted_telegram_updates(bot_name="apix") == 1
    row = await _row(inbox_store, "apix", 45)
    assert row.status == "unknown"
    assert row.last_error_code == "worker_interrupted"
    assert row.payload == {}

    async def never_dispatch(_payload):
        raise AssertionError("an uncertain paid update must not be replayed")

    assert not await inbox.process_saved_telegram_update(bot_name="apix", update_id=45, dispatch=never_dispatch)


@pytest.mark.asyncio
async def test_concurrent_workers_claim_one_saved_update_once(inbox_store):
    await inbox.enqueue_telegram_update(bot_name="apix", update_id=46, payload={"update_id": 46})

    claims = await asyncio.gather(
        inbox.claim_pending_telegram_update(bot_name="apix"),
        inbox.claim_pending_telegram_update(bot_name="apix"),
    )

    assert [claim["update_id"] for claim in claims if claim is not None] == [46]
    assert (await _row(inbox_store, "apix", 46)).attempts == 1


@pytest.mark.asyncio
async def test_webhook_acknowledges_saved_callback_and_precheckout_bypasses_blocked_worker(
    inbox_store, monkeypatch
):
    from httpx import ASGITransport, AsyncClient

    import main

    monkeypatch.setattr(main.settings, "TELEGRAM_WEBHOOK_INBOX_ENABLED", True)
    monkeypatch.setattr(main, "redis_client", None)
    monkeypatch.setattr(main, "_recent_telegram_updates", {})
    monkeypatch.setattr(main, "_processing_telegram_updates", {})
    callback_started = asyncio.Event()
    release_callback = asyncio.Event()
    received = []

    async def dispatch(update):
        received.append(update.update_id)
        if update.callback_query is not None:
            callback_started.set()
            await release_callback.wait()
        return "completed", None

    monkeypatch.setattr(main, "_process_telegram_update", dispatch)
    actor = {"id": 42, "first_name": "Test", "is_bot": False}
    callback = {
        "update_id": 101,
        "callback_query": {"id": "test-callback", "from": actor, "chat_instance": "test", "data": "test"},
    }
    pre_checkout = {
        "update_id": 102,
        "pre_checkout_query": {
            "id": "test-pre-checkout",
            "from": actor,
            "currency": "XTR",
            "total_amount": 1,
            "invoice_payload": "test",
        },
    }
    headers = {"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET}
    bot_name = main._telegram_inbox_bot_name()
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post(main.settings.WEBHOOK_PATH, headers=headers, json=callback)
        assert response.status_code == 200
        assert (await _row(inbox_store, bot_name, 101)).status == "pending"
        assert not received

        stop = asyncio.Event()
        worker = asyncio.create_task(inbox.run_telegram_update_worker(
            stop, bot_name=bot_name, dispatch=main._dispatch_saved_telegram_update, poll_seconds=0.01
        ))
        try:
            await asyncio.wait_for(callback_started.wait(), timeout=2)
            duplicate = await client.post(main.settings.WEBHOOK_PATH, headers=headers, json=callback)
            assert duplicate.status_code == 200
            payment_response = await asyncio.wait_for(
                client.post(main.settings.WEBHOOK_PATH, headers=headers, json=pre_checkout), timeout=1
            )
            assert payment_response.status_code == 200
            assert received == [101, 102]
            assert await _row(inbox_store, bot_name, 102) is None
        finally:
            stop.set()
            release_callback.set()
            await asyncio.wait_for(worker, timeout=2)

    assert (await _row(inbox_store, bot_name, 101)).status == "completed"


@pytest.mark.asyncio
async def test_webhook_retries_when_inbox_persistence_fails(monkeypatch):
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient

    import main

    monkeypatch.setattr(main.settings, "TELEGRAM_WEBHOOK_INBOX_ENABLED", True)
    monkeypatch.setattr(main, "enqueue_telegram_update", AsyncMock(side_effect=OSError))
    dispatch = AsyncMock()
    monkeypatch.setattr(main, "_process_telegram_update", dispatch)
    headers = {"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post(main.settings.WEBHOOK_PATH, headers=headers, json={"update_id": 103})

    assert response.status_code == 503
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_receipt,expected", [(b"done", 200), (b"1", 200), (b"processing:old", 503)])
async def test_inbox_cutover_respects_legacy_telegram_receipts(
    inbox_store, monkeypatch, legacy_receipt, expected
):
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient

    import main

    monkeypatch.setattr(main.settings, "TELEGRAM_WEBHOOK_INBOX_ENABLED", True)
    redis = AsyncMock()
    redis.get.return_value = legacy_receipt
    monkeypatch.setattr(main, "redis_client", redis)
    monkeypatch.setattr(main, "_recent_telegram_updates", {})
    monkeypatch.setattr(main, "_processing_telegram_updates", {})
    dispatch = AsyncMock()
    monkeypatch.setattr(main, "_process_telegram_update", dispatch)
    headers = {"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post(main.settings.WEBHOOK_PATH, headers=headers, json={"update_id": 104})

    assert response.status_code == expected
    assert await _row(inbox_store, main._telegram_inbox_bot_name(), 104) is None
    dispatch.assert_not_awaited()
