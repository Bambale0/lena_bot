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
    await miniapp_routes._notify_direct_image_result_in_bot(
        user=SimpleNamespace(tg_id=2), gen=SimpleNamespace(id=12), result_urls=urls,
    )
    assert bot.send_photo.await_count == int(stage in {"photo", "document"})
    assert bot.send_media_group.await_count == int(stage == "album")
    assert bot.send_document.await_count == int(stage == "document")
    assert bot.send_message.await_count == int(stage == "document")
    bot.session.close.assert_awaited_once()
