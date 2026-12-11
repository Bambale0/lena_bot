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
