from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.happywan_checkout import HappyWanInput
from bot.handlers.happywan import _body, _start


def test_bot_edit_uses_shared_contract_and_same_intent():
    intent = str(uuid4())
    data = {"intent": intent, "prompt": "Retouch Video1", "draft": HappyWanInput(
        scenario="edit", duration=30, aspect_ratio="9:16",
        video_urls=["https://apix.example/uploads/happywan/5/video.mp4"],
    ).model_dump()}
    req = _body(data, confirmed=8)
    payload = req.happywan.recipe(req.prompt)
    assert req.intent_id == intent and req.quoted_credits == 8
    assert "duration" not in payload and "aspect_ratio" not in payload
    assert len(payload["video_urls"]) == 1


@pytest.mark.asyncio
async def test_bot_disabled_happywan_does_not_open_workflow(monkeypatch):
    monkeypatch.setattr("bot.handlers.happywan.happywan_is_open", AsyncMock(return_value=False))
    message, state = AsyncMock(), AsyncMock()
    await _start(message, object(), state)
    message.answer.assert_awaited_once()
    state.clear.assert_not_awaited()
    state.set_state.assert_not_awaited()
