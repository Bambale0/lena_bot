from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Chat, Message, User

from api.happywan_checkout import HappyWanInput
from api.happywan_feed import FeedRecipe
from api.happywan_trend_recipe import Slot
from bot.handlers import feed, happywan
from db.models import GenerationStatus


@pytest.mark.asyncio
async def test_public_happywan_repeat_in_chat_opens_native_form(monkeypatch):
    from api import happywan_feed, happywan_trend_public

    gen = SimpleNamespace(id=42, model="happywan", user_id=8, is_public_feed=True,
                          status=GenerationStatus.done, input_params={})
    recipe = FeedRecipe(prompt="hidden author recipe", options=HappyWanInput(
        scenario="reference", duration=7, resolution="1080p"),
        slots=(Slot(id="image_1", kind="image", title="Фото 1"),))
    bound = SimpleNamespace(trend_id=-42, revision=3, recipe=recipe)
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=gen))
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(happywan_feed, "load_feed", AsyncMock(return_value=bound))
    monkeypatch.setattr(happywan_trend_public, "authorize_public_checkout", AsyncMock(return_value=(bound, None)))
    quote = AsyncMock()
    admit = AsyncMock()
    monkeypatch.setattr(happywan_trend_public, "quote_happywan_trend", quote)
    monkeypatch.setattr(happywan_trend_public, "admit_happywan_trend", admit)
    sent = AsyncMock()
    monkeypatch.setattr(Message, "answer", sent)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    call = CallbackQuery(id="fixture", chat_instance="fixture", data="feed:use:42",
                         from_user=User(id=33, is_bot=False, first_name="Synthetic"),
                         message=Message(message_id=7, date=datetime.now(timezone.utc),
                                         chat=Chat(id=33, type=ChatType.PRIVATE)))
    state = AsyncMock()
    state.get_data.side_effect = lambda: state.set_data.await_args.args[0]
    await feed.cb_feed_use(call, object(), SimpleNamespace(id=7), state)
    state.set_state.assert_awaited_once()
    assert state.set_data.await_args is not None
    data = state.set_data.await_args.args[0]
    assert "hidden author recipe" not in repr(data)
    assert "hidden author recipe" not in repr(sent.await_args_list)
    assert all(not button.url and not button.web_app
               for row in sent.await_args.kwargs["reply_markup"].inline_keyboard for button in row)
    quote.assert_not_awaited()
    admit.assert_not_awaited()
