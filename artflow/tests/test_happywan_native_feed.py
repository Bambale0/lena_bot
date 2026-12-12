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
    quote = AsyncMock(return_value={"cost_credits": 20, "billable_seconds": 7,
                                    "can_run": True, "confirmation": "a" * 100})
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
    # The required viewer photo was not attached; no quote or launch yet.
    quote.assert_not_awaited()
    admit.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_repeat_upload_estimate_and_single_explicit_launch(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import PhotoSize

    from api import happywan_trend_public

    user = SimpleNamespace(id=7, credits=100)
    session = AsyncMock()
    storage = MemoryStorage()
    state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=33, user_id=33))
    recipe = FeedRecipe(prompt="private source prompt", options=HappyWanInput(
        scenario="reference", duration=7, resolution="1080p", aspect_ratio="9:16"),
        slots=(Slot(id="image_1", kind="image", title="Фото 1"),))
    bound = SimpleNamespace(trend_id=-42, revision=3, recipe=recipe)
    sent = AsyncMock()
    monkeypatch.setattr(Message, "answer", sent)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=33, type=ChatType.PRIVATE))

    def call(data):
        return CallbackQuery(id="fixture", chat_instance="fixture", data=data,
                             from_user=User(id=33, is_bot=False, first_name="Synthetic"), message=message)

    quote = AsyncMock(return_value={"cost_credits": 20, "billable_seconds": 7,
                                    "can_run": True, "confirmation": "a" * 100})
    admit = AsyncMock(return_value={"task": {"id": 123}, "replayed": False})
    monkeypatch.setattr(happywan_trend_public, "quote_happywan_trend", quote)
    monkeypatch.setattr(happywan_trend_public, "admit_happywan_trend", admit)
    await happywan._start_curated(call("feed:use:42"), state, user, bound, session)
    assert (await state.get_data())["public_recipe"]["duration"] == 7
    quote.assert_not_awaited()
    admit.assert_not_awaited()
    upload = AsyncMock(return_value={"asset_id": "signed-viewer-asset-0123456789"})
    monkeypatch.setattr(happywan_trend_public, "upload_happywan_reader_asset", upload)
    bot = AsyncMock()
    photo = message.model_copy(update={"photo": [PhotoSize(file_id="photo", file_unique_id="unique",
                                                             width=16, height=16, file_size=20)]})
    await happywan.curated_upload(photo, state, session, user, bot)
    assert upload.await_args.args[:4] == (-42, 7, 3, "image_1")
    assert upload.await_args.args[-2:] == (session, user)
    assert (await state.get_data())["reader_assets"] == {"image_1": "signed-viewer-asset-0123456789"}
    # A second photo cannot overwrite the required slot or leak through.
    await happywan.curated_upload(photo, state, session, user, bot)
    assert upload.await_count == 1

    body = quote.await_args.args[1]
    assert quote.await_args.args[0] == -42
    assert (body.owner_id, body.revision, body.reader_assets) == (7, 3, {"image_1": "signed-viewer-asset-0123456789"})
    first = f'hwc:run:{(await state.get_data())["intent"]}'
    assert (await state.get_data())["shown_price"] == 20
    admit.assert_not_awaited()

    await happywan.curated_action(call("hwc:seconds:1"), session, user, state)
    assert (await state.get_data())["options"]["duration"] == 8
    await happywan.curated_action(call(first), session, user, state)
    admit.assert_not_awaited()
    assert quote.await_args.args[1].options.duration == 8
    second = f'hwc:run:{(await state.get_data())["intent"]}'
    assert first != second
    await happywan.curated_action(call(second), session, user, state)
    admit.assert_awaited_once()
    assert admit.await_args.args[0] == -42
    assert admit.await_args.args[1].confirmation == "a" * 100
    assert admit.await_args.kwargs == {"surface": "telegram"}
    assert await state.get_state() is None
    assert "123" in sent.await_args.args[0]


@pytest.mark.asyncio
async def test_native_repeat_revision_error_cannot_admit(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from fastapi import HTTPException

    from api import happywan_trend_public

    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=33, user_id=33))
    session = AsyncMock()
    from sqlalchemy.exc import MissingGreenlet

    expired = False

    class Actor:
        @property
        def id(self):
            if expired:
                raise MissingGreenlet("attribute expired by rollback")
            return 7

    async def rollback():
        nonlocal expired
        expired = True

    async def refresh(actor):
        nonlocal expired
        assert actor is user and expired
        expired = False

    user = Actor()
    session.rollback = AsyncMock(side_effect=rollback)
    session.refresh = AsyncMock(side_effect=refresh)
    await state.set_state(happywan.HappyWanFSM.curated)
    recipe = FeedRecipe(prompt="fixture", options=HappyWanInput(duration=5), slots=())
    await state.set_data({"source": -42, "owner_id": 7, "revision": 3, "reader_assets": {},
                          "options": {}, "intent": "fixture", "shown_price": 20, "public_recipe": recipe.public()})
    call = CallbackQuery(id="fixture", chat_instance="fixture", data="hwc:run:fixture",
                         from_user=User(id=33, is_bot=False, first_name="Synthetic"),
                         message=Message(message_id=7, date=datetime.now(timezone.utc),
                                         chat=Chat(id=33, type=ChatType.PRIVATE)))
    sent = AsyncMock()
    monkeypatch.setattr(Message, "answer", sent)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    admit = AsyncMock(side_effect=HTTPException(409, "Рецепт изменился"))
    monkeypatch.setattr(happywan_trend_public, "admit_happywan_trend", admit)
    async def read_actor(_source, _body, _session, actor, **_kwargs):
        assert actor.id == 7
        return {"cost_credits": 20, "billable_seconds": 5,
                "can_run": True, "confirmation": "b" * 100}

    monkeypatch.setattr(happywan_trend_public, "quote_happywan_trend", AsyncMock(side_effect=read_actor))
    await happywan.curated_action(call, session, user, state)
    session.rollback.assert_awaited_once()
    session.refresh.assert_awaited_once_with(user)
    assert user.id == 7
    assert (await state.get_data())["pending_confirmation"] is None
    assert "Рецепт изменился" in sent.await_args.args[0]
    await happywan.curated_action(call, session, user, state)
    admit.assert_awaited_once()


@pytest.mark.asyncio
async def test_native_history_and_legacy_result_buttons_use_owned_recipe(monkeypatch):
    gen = SimpleNamespace(id=91, model="happywan", user_id=7, is_public_feed=False)
    user, session, state = SimpleNamespace(id=7), object(), AsyncMock()
    monkeypatch.setattr(feed.repo, "get_generation_by_id", AsyncMock(return_value=gen))
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=None))
    repeat = AsyncMock()
    monkeypatch.setattr(happywan, "repeat_owned_generation", repeat)
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=33, type=ChatType.PRIVATE))
    call = CallbackQuery(id="fixture", chat_instance="fixture", data="feed:again:91",
                         from_user=User(id=33, is_bot=False, first_name="Synthetic"), message=message)
    await feed.cb_feed_again(call, session, user, state, AsyncMock())
    repeat.assert_awaited_once_with(call, session, state, gen, user)
    remix = call.model_copy(update={"data": "feed:remix:91"})
    await feed.cb_feed_remix(remix, session, user, state)
    assert repeat.await_count == 2
    assert repeat.await_args.args == (remix, session, state, gen, user)
