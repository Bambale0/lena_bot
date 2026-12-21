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
    assert button.callback_data == f'hwpay:open:{data["intent"]}'
    create.assert_not_awaited()
    state.clear.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["compose", "curated"])
async def test_bot_topup_round_trip_preserves_draft_without_submit(monkeypatch, flow):
    from types import SimpleNamespace

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage, StorageKey

    from bot.handlers import happywan, payment
    from bot.middlewares.navigation import NavigationMiddleware
    from tests.factories import make_callback

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=123456, user_id=123456))
    authoring = getattr(happywan.HappyWanFSM, flow)
    draft = {"intent": str(uuid4()), "prompt": "Smoke", "draft": {"duration": 12},
             "reader_assets": {"photo": "owned"}, "options": {"personalization": "Snow"}}
    await state.set_state(authoring)
    await state.set_data(draft)
    db_user, session = SimpleNamespace(language="ru"), AsyncMock()
    monkeypatch.setattr(payment.repo, "get_active_price_plans", AsyncMock(return_value=[]))
    show = AsyncMock()
    create = AsyncMock()
    monkeypatch.setattr(happywan, f"_show_{flow}", show)
    monkeypatch.setattr(happywan, "create_happywan_job", create)

    intent = draft["intent"]
    opened = make_callback(data=f"hwpay:open:{intent}")
    await happywan.open_topup(opened, session, db_user, state)
    assert await state.get_state() == happywan.HappyWanFSM.paying.state
    for key, value in draft.items():
        assert (await state.get_data())[key] == value
    resume = f"hwpay:resume:{intent}"
    markup = opened.message.edit_text.await_args.kwargs["reply_markup"]
    assert resume in [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "promo:enter" not in [b.callback_data for row in markup.inline_keyboard for b in row]

    back = make_callback(data="menu:topup")
    async def render(event, data):
        await payment.cb_topup(event, session, db_user, state)
    await NavigationMiddleware()(render, back, {"state": state})
    assert await state.get_state() == happywan.HappyWanFSM.paying.state
    assert (await state.get_data())["payment_return_callback"] == resume

    stale = make_callback(data=f"hwpay:resume:{uuid4()}")
    await happywan.resume_topup(stale, session, db_user, state)
    show.assert_not_awaited()
    resumed = make_callback(data=resume)
    await happywan.resume_topup(resumed, session, db_user, state)
    assert await state.get_state() == authoring.state
    for key, value in draft.items():
        assert (await state.get_data())[key] == value
    assert not (await state.get_data())["payment_return_callback"]
    show.assert_awaited_once()
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_unrelated_public_topup_does_not_inherit_happywan_draft():
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage, StorageKey

    from bot.handlers.happywan import HappyWanFSM
    from bot.middlewares.navigation import NavigationMiddleware
    from tests.factories import make_callback

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=123456, user_id=123456))
    await state.set_state(HappyWanFSM.paying)
    await state.set_data({"happywan_payment_message_id": 2000, "intent": str(uuid4())})
    call = make_callback(data="menu:topup")  # Message 1001, not the scoped panel.
    handler = AsyncMock()
    await NavigationMiddleware()(handler, call, {"state": state})
    assert await state.get_state() is None
    assert await state.get_data() == {}
    handler.assert_awaited_once()
