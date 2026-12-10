from __future__ import annotations

import asyncio

import pytest
from aiogram.exceptions import TelegramForbiddenError
from httpx import ASGITransport, AsyncClient

import main
from main import app


@pytest.mark.asyncio
async def test_midjourney_webhook_requires_secret_in_production(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "ENV", "production")
    monkeypatch.setattr(main.settings, "MIDJOURNEY_WEBHOOK_SECRET", "")
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(main.settings.MIDJOURNEY_WEBHOOK_PATH, json={"taskId": "mj-1"})

    assert response.status_code == 503


@pytest.mark.asyncio
async def test_midjourney_webhook_rejects_wrong_secret(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "ENV", "production")
    monkeypatch.setattr(main.settings, "MIDJOURNEY_WEBHOOK_SECRET", "expected-secret")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"{main.settings.MIDJOURNEY_WEBHOOK_PATH}?secret=wrong",
            json={"taskId": "mj-1"},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_telegram_webhook_acks_blocked_user_updates(monkeypatch) -> None:
    class ForbiddenDispatcher:
        async def feed_update(self, bot, update) -> None:
            raise TelegramForbiddenError(
                method=object(),
                message="Forbidden: bot was blocked by the user",
            )

    monkeypatch.setattr(main, "dp", ForbiddenDispatcher())
    monkeypatch.setattr(main, "bot", object())
    monkeypatch.setattr(main, "redis_client", None)
    main._recent_telegram_updates.clear()
    main._processing_telegram_updates.clear()

    update = {
        "update_id": 1,
        "message": {
            "message_id": 10,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start",
        },
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET},
            json=update,
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_telegram_webhook_rejects_spoofed_telegram_ip_without_secret(monkeypatch) -> None:
    class CountingDispatcher:
        def __init__(self) -> None:
            self.calls = 0

        async def feed_update(self, bot, update) -> None:
            self.calls += 1

    dispatcher = CountingDispatcher()
    monkeypatch.setattr(main, "dp", dispatcher)
    monkeypatch.setattr(main, "bot", object())
    monkeypatch.setattr(main, "redis_client", None)
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "expected-secret")
    main._recent_telegram_updates.clear()
    main._processing_telegram_updates.clear()

    update = {
        "update_id": 987655,
        "message": {
            "message_id": 10,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start",
        },
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Forwarded-For": "91.108.5.111"},
            json=update,
        )

    assert response.status_code == 403
    assert dispatcher.calls == 0


@pytest.mark.asyncio
async def test_telegram_webhook_requires_secret_in_production(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "ENV", "production")
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "")
    update = {"update_id": 987656}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Forwarded-For": "91.108.5.111"},
            json=update,
        )

    assert response.status_code == 503


@pytest.mark.asyncio
async def test_telegram_webhook_ignores_duplicate_update(monkeypatch) -> None:
    class CountingDispatcher:
        def __init__(self) -> None:
            self.calls = 0

        async def feed_update(self, bot, update) -> None:
            self.calls += 1

    dispatcher = CountingDispatcher()
    monkeypatch.setattr(main, "dp", dispatcher)
    monkeypatch.setattr(main, "bot", object())
    monkeypatch.setattr(main, "redis_client", None)
    main._recent_telegram_updates.clear()
    main._processing_telegram_updates.clear()

    update = {
        "update_id": 987654,
        "message": {
            "message_id": 10,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start",
        },
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET},
            json=update,
        )
        second = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET},
            json=update,
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert dispatcher.calls == 1


@pytest.mark.asyncio
async def test_telegram_webhook_redelivers_after_processing_failure(monkeypatch) -> None:
    class FlakyDispatcher:
        def __init__(self) -> None:
            self.calls = 0

        async def feed_update(self, bot, update) -> None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("simulated transient failure")

    dispatcher = FlakyDispatcher()
    monkeypatch.setattr(main, "dp", dispatcher)
    monkeypatch.setattr(main, "bot", object())
    monkeypatch.setattr(main, "redis_client", None)
    main._recent_telegram_updates.clear()
    main._processing_telegram_updates.clear()

    update = {
        "update_id": 987657,
        "message": {
            "message_id": 10,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start",
        },
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET},
            json=update,
        )
        second = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET},
            json=update,
        )
        duplicate = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET},
            json=update,
        )

    assert first.status_code == 503
    assert second.status_code == 200
    assert duplicate.status_code == 200
    assert dispatcher.calls == 2


@pytest.mark.asyncio
async def test_telegram_webhook_does_not_ack_while_same_update_is_processing(monkeypatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingDispatcher:
        async def feed_update(self, bot, update) -> None:
            started.set()
            await release.wait()

    monkeypatch.setattr(main, "dp", BlockingDispatcher())
    monkeypatch.setattr(main, "bot", object())
    monkeypatch.setattr(main, "redis_client", None)
    main._recent_telegram_updates.clear()
    main._processing_telegram_updates.clear()

    update = {
        "update_id": 987658,
        "message": {
            "message_id": 10,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start",
        },
    }
    headers = {"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first_task = asyncio.create_task(
            client.post(main.settings.WEBHOOK_PATH, headers=headers, json=update)
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        duplicate = await client.post(main.settings.WEBHOOK_PATH, headers=headers, json=update)
        release.set()
        first = await first_task

    assert duplicate.status_code == 503
    assert first.status_code == 200


@pytest.mark.asyncio
async def test_telegram_inflight_retry_acks_only_after_original_completes(monkeypatch, caplog) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    duplicate_claimed = asyncio.Event()
    dispatch_count = 0

    class BlockingDispatcher:
        async def feed_update(self, bot, update) -> None:
            nonlocal dispatch_count
            dispatch_count += 1
            started.set()
            await release.wait()

    claim_real = main._claim_telegram_update

    async def observing_claim(update_id):
        outcome = await claim_real(update_id)
        if outcome[0] == "processing":
            duplicate_claimed.set()
        return outcome

    monkeypatch.setattr(main, "dp", BlockingDispatcher())
    monkeypatch.setattr(main, "bot", object())
    monkeypatch.setattr(main, "redis_client", None)
    monkeypatch.setattr(main, "_claim_telegram_update", observing_claim)
    main._recent_telegram_updates.clear()
    main._processing_telegram_updates.clear()
    caplog.set_level("INFO", logger=main.logger.name)
    update = {
        "update_id": 987659,
        "message": {
            "message_id": 11,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start opaque-invitation",
            "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
        },
    }
    headers = {"X-Telegram-Bot-Api-Secret-Token": main.settings.WEBHOOK_SECRET}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        original = asyncio.create_task(client.post(main.settings.WEBHOOK_PATH, headers=headers, json=update))
        await asyncio.wait_for(started.wait(), timeout=5)
        duplicate = asyncio.create_task(client.post(main.settings.WEBHOOK_PATH, headers=headers, json=update))
        await asyncio.wait_for(duplicate_claimed.wait(), timeout=5)
        release.set()
        first_response, retry_response = await asyncio.wait_for(asyncio.gather(original, duplicate), timeout=5)

    assert first_response.status_code == retry_response.status_code == 200
    assert dispatch_count == 1
    assert "kind=start_deep_link" in caplog.text
    assert "opaque-invitation" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("marker", "completed"), [(b"done", True), ("1", True), (b"processing:holder", False), (None, False)])
async def test_duplicate_completion_uses_only_definitive_redis_marker(monkeypatch, marker, completed) -> None:
    from unittest.mock import AsyncMock

    client = AsyncMock()
    client.get.return_value = marker
    monkeypatch.setattr(main, "redis_client", client)
    assert await main._telegram_duplicate_completed(987660) is completed
    client.get.assert_awaited_once_with(f"telegram:update:{main.settings.BOT_USERNAME}:987660")
    client.set.assert_not_awaited()
    client.eval.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_completion_remains_retryable_if_redis_fails(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    client = AsyncMock()
    client.get.side_effect = TimeoutError
    monkeypatch.setattr(main, "redis_client", client)
    assert not await main._telegram_duplicate_completed(987661)
