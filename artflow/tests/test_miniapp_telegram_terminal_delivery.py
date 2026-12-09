from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import BufferedInputFile

from api import miniapp_routes
from bot.utils import telegram_images


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["photo", "album", "document"])
async def test_miniapp_forbidden_does_not_send_alternate_media(monkeypatch, stage):
    refusal = TelegramForbiddenError(method=object(), message="Forbidden: bot was blocked by the user")
    bot = SimpleNamespace(
        send_photo=AsyncMock(side_effect=refusal if stage == "photo" else None),
        send_media_group=AsyncMock(side_effect=refusal if stage == "album" else None),
        send_document=AsyncMock(side_effect=refusal if stage == "document" else None),
        send_message=AsyncMock(),
        session=SimpleNamespace(close=AsyncMock()),
    )
    monkeypatch.setattr(miniapp_routes, "Bot", lambda **_: bot)
    monkeypatch.setattr(miniapp_routes, "_direct_result_should_notify_bot", lambda *_, **__: True)
    monkeypatch.setattr(telegram_images, "download_image_bytes", AsyncMock(return_value=b"synthetic-payload"))
    monkeypatch.setattr(telegram_images, "prepare_photo_upload", lambda **_: BufferedInputFile(b"x", filename="x.png"))
    urls = ["https://example.test/1.png", "https://example.test/2.png"] if stage == "album" else ["https://example.test/1.png"]
    from db.models import GenerationStatus

    generation = SimpleNamespace(id=12, image_session_id=None)
    row = SimpleNamespace(id=12, status=GenerationStatus.done, result_url=urls[0], result_urls=tuple(urls))
    persisted = AsyncMock(return_value=row)
    finish = AsyncMock(return_value=row)
    refund = AsyncMock()
    monkeypatch.setattr(miniapp_routes.repo, "update_generation_task", AsyncMock())
    monkeypatch.setattr(miniapp_routes.repo, "finish_generation", finish)
    monkeypatch.setattr(miniapp_routes.repo, "get_generation_by_id", persisted)
    monkeypatch.setattr(miniapp_routes.repo, "fail_generation_and_refund", refund)
    session = object()
    result = SimpleNamespace(task_id="comet:image:direct", url=urls[0], result_urls=urls)
    refreshed, won = await miniapp_routes._finish_direct_image_result(session, generation, result)
    assert won and refreshed.status == GenerationStatus.done
    finish.assert_awaited_once_with(session, 12, urls[0], result_urls=urls)
    await miniapp_routes._notify_direct_image_result_in_bot(
        user=SimpleNamespace(tg_id=2), gen=refreshed, result_urls=urls,
    )
    view = await miniapp_routes.repo.get_generation_by_id(session, 12)
    assert view.status == GenerationStatus.done and view.result_urls == tuple(urls)
    assert finish.await_count == 1
    refund.assert_not_awaited()
    assert bot.send_photo.await_count == int(stage in {"photo", "document"})
    assert bot.send_media_group.await_count == int(stage == "album")
    assert bot.send_document.await_count == int(stage == "document")
    assert bot.send_message.await_count == int(stage == "document")
    bot.session.close.assert_awaited_once()
