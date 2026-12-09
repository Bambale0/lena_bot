from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Update
from httpx import ASGITransport, AsyncClient

import main
from main import app


def _update(update_id: int = 987654) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10,
            "date": 1779638390,
            "chat": {"id": 123, "type": "private", "first_name": "Test"},
            "from": {"id": 123, "is_bot": False, "first_name": "Test"},
            "text": "/start",
        },
    }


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
async def test_telegram_webhook_acknowledges_only_after_durable_insert(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "expected-secret")
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "enqueue_telegram_update", enqueue)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
            json=_update(987654),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    enqueue.assert_awaited_once()
    kwargs = enqueue.await_args.kwargs
    assert kwargs["update_id"] == 987654
    assert kwargs["payload"]["update_id"] == 987654
    assert kwargs["bot_name"]


@pytest.mark.asyncio
async def test_telegram_duplicate_delivery_is_acked_without_requeue(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "expected-secret")
    enqueue = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(main, "enqueue_telegram_update", enqueue)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
            json=_update(987655),
        )
        second = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
            json=_update(987655),
        )

    assert first.status_code == second.status_code == 200
    assert enqueue.await_count == 2


@pytest.mark.asyncio
async def test_telegram_webhook_returns_503_when_inbox_persistence_fails(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "expected-secret")
    enqueue = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(main, "enqueue_telegram_update", enqueue)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
            json=_update(987656),
        )

    assert response.status_code == 503
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_telegram_webhook_rejects_spoofed_telegram_ip_without_secret(monkeypatch) -> None:
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "enqueue_telegram_update", enqueue)
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "expected-secret")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Forwarded-For": "91.108.5.111"},
            json=_update(987657),
        )

    assert response.status_code == 403
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_webhook_requires_secret_in_production(monkeypatch) -> None:
    monkeypatch.setattr(main.settings, "ENV", "production")
    monkeypatch.setattr(main.settings, "WEBHOOK_SECRET", "")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            main.settings.WEBHOOK_PATH,
            headers={"X-Forwarded-For": "91.108.5.111"},
            json={"update_id": 987658},
        )

    assert response.status_code == 503


@pytest.mark.asyncio
async def test_terminal_telegram_error_is_recorded_as_failed(monkeypatch) -> None:
    class ForbiddenDispatcher:
        async def feed_update(self, bot, update) -> None:
            raise TelegramForbiddenError(method=object(), message="Forbidden: bot was blocked by the user")

    monkeypatch.setattr(main, "dp", ForbiddenDispatcher())
    monkeypatch.setattr(main, "bot", object())

    outcome = await main._process_telegram_update(Update.model_validate(_update(987659)))

    assert outcome == ("failed", "telegram_forbidden")
