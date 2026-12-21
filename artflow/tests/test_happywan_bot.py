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


@pytest.mark.asyncio
async def test_bot_shortage_opens_topup_without_queuing(monkeypatch):
    from bot.handlers.happywan import _submit_compose

    data = {"intent": str(uuid4()), "prompt": "Smoke", "draft": HappyWanInput().model_dump()}
    state, message = AsyncMock(), AsyncMock()
    state.get_data.return_value = data
    quote = AsyncMock(return_value={"can_run": False, "cost_credits": 10, "billable_seconds": 5})
    create = AsyncMock()
    monkeypatch.setattr("bot.handlers.happywan.happywan_quote_response", quote)
    monkeypatch.setattr("bot.handlers.happywan.create_happywan_job", create)

    await _submit_compose(message, state, AsyncMock(), object(), "Smoke")

    markup = message.answer.await_args.kwargs["reply_markup"]
    button, = markup.inline_keyboard[0]
    assert button.callback_data == "menu:topup"
    create.assert_not_awaited()
    state.clear.assert_not_awaited()
