from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, Update, User

from api.happywan_checkout import HappyWanInput
from bot.handlers import feed, happywan, image_gen, video_gen, video_wizard
from db.models import GenerationStatus, GenerationType

TG_USER = User(id=33, is_bot=False, first_name="Synthetic")
DB_USER = SimpleNamespace(id=7, credits=50)


def callback(data, chat=ChatType.PRIVATE):
    return CallbackQuery(
        id="fixture", from_user=TG_USER, chat_instance="fixture", data=data,
        message=Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=33, type=chat)),
    )


def buttons(markup):
    return [btn.callback_data for row in markup.inline_keyboard for btn in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ("recommendations", "all", "ordinary-group"))
@pytest.mark.parametrize("open_flag", (True, False))
async def test_photo_model_menu_uses_native_callback(monkeypatch, surface, open_flag):
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=open_flag))
    target = video_gen if surface == "ordinary-group" else video_wizard
    edit = AsyncMock()
    monkeypatch.setattr(target, "safe_edit_message", edit)
    answer = AsyncMock()
    monkeypatch.setattr(target, "safe_answer_callback", answer)
    model = SimpleNamespace(model_key="grok-imagine-video-1-5-preview", display_name="Grok", credits=1)
    monkeypatch.setattr(target.repo, "get_all_model_costs", AsyncMock(return_value=[]))
    monkeypatch.setattr(target, "visible_model_costs", AsyncMock(return_value=[model]))
    state = AsyncMock()
    if surface == "recommendations":
        monkeypatch.setattr(video_wizard, "model_cost_display_text", lambda *args, **kwargs: "1")
        await video_wizard.choose_video_scenario(callback("vid_wizard:scenario:image"), state, object())
    elif surface == "all":
        monkeypatch.setattr(video_wizard, "video_models_kb", lambda *args: InlineKeyboardMarkup(inline_keyboard=[[]]))
        await video_wizard.show_scenario_models(callback("vid_wizard:models:image"), state, object())
    else:
        monkeypatch.setattr(video_gen, "video_models_kb", lambda *args: InlineKeyboardMarkup(inline_keyboard=[[]]))
        await video_gen.cb_video_group(callback("vid_group:i2v"), object(), state)
    result = buttons(edit.await_args.kwargs["reply_markup"])
    assert ("hw:photo" in result) is open_flag and "vid_model:happywan" not in result


@pytest.mark.asyncio
async def test_photo_result_preserves_grok_and_happywan_prefills_owned_reference(monkeypatch):
    photo = SimpleNamespace(
        user_id=7, result_url="https://synthetic.example/uploads/source.png",
        gen_type=GenerationType.image, status=GenerationStatus.done,
    )
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(happywan.repo, "get_generation_by_id", AsyncMock(return_value=photo))
    edit, sent = AsyncMock(), AsyncMock()
    monkeypatch.setattr(image_gen, "safe_edit_message", edit)
    monkeypatch.setattr(image_gen, "safe_answer_callback", AsyncMock())
    await image_gen.cb_image_session_animate(callback("img_session:animate:81"), object(), AsyncMock(), DB_USER)
    assert buttons(edit.await_args.kwargs["reply_markup"]) == ["hw:animate:81", "img_session:animate-grok:81"]
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(Message, "answer", sent)
    monkeypatch.setattr(happywan, "_read_own_photo", lambda url: (b"synthetic-photo", "source.png"))
    upload = AsyncMock(return_value={"url": "https://synthetic.example/uploads/happywan/7/a.png", "kind": "image"})
    monkeypatch.setattr(happywan, "store_happywan_asset", upload)
    quote, job = AsyncMock(), AsyncMock()
    monkeypatch.setattr(happywan, "happywan_quote_response", quote)
    monkeypatch.setattr(happywan, "create_happywan_job", job)
    state = AsyncMock()
    state.get_data.side_effect = lambda: state.set_data.await_args.args[0]
    await happywan.animate_own_photo(callback("hw:animate:81"), object(), DB_USER, state)
    draft = state.set_data.await_args.args[0]["draft"]
    assert draft["scenario"] == "reference" and draft["image_urls"] == [upload.return_value["url"]]
    upload.assert_awaited_once_with(b"synthetic-photo", "source.png", user_id=7)
    quote.assert_not_awaited()
    job.assert_not_awaited()
    await happywan.animate_own_photo(callback("hw:animate:81"), object(), SimpleNamespace(id=8), state)
    assert upload.await_count == 1


@pytest.mark.asyncio
async def test_owner_repeat_prefills_exact_recipe_but_not_charge(monkeypatch):
    recipe = HappyWanInput(
        scenario="reference", duration=7, resolution="1080p",
        image_urls=["https://synthetic.example/uploads/happywan/7/ref.png"],
    ).recipe("Move the portrait")
    gen = SimpleNamespace(
        id=91, user_id=7, model="happywan", status=GenerationStatus.done, prompt=recipe["prompt"],
        source_feed_gen_id=None, input_params={"happywan_recipe": recipe},
    )
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(happywan.repo, "get_generation_by_id", AsyncMock(return_value=gen))
    monkeypatch.setattr(happywan.repo, "get_public_feed_generation", AsyncMock(return_value=gen))
    monkeypatch.setattr(Message, "answer", AsyncMock())
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    paid, quote = AsyncMock(), AsyncMock()
    monkeypatch.setattr(happywan, "create_happywan_job", paid)
    monkeypatch.setattr(happywan, "happywan_quote_response", quote)
    state = AsyncMock()
    state.get_data.side_effect = lambda: state.set_data.await_args.args[0]
    markup = InlineKeyboardMarkup(inline_keyboard=[])
    call, session = callback("hw:feed:91"), object()
    assert buttons(await happywan.with_repeat_entry(markup, call, session, DB_USER, gen)) == ["hw:feed:91"]
    assert buttons(await happywan.with_repeat_entry(markup, call, session, SimpleNamespace(id=8), gen)) == []
    await happywan.repeat_public_own_happywan(call, session, DB_USER, state)
    draft = state.set_data.await_args.args[0]
    assert draft["prompt"] == recipe["prompt"] and draft["draft"]["duration"] == 7
    assert draft["draft"]["image_urls"] == recipe["image_urls"] and "quote" not in draft
    paid.assert_not_awaited()
    quote.assert_not_awaited()
    assert happywan.own_repeat_recipe(SimpleNamespace(**{**vars(gen), "source_feed_gen_id": 121}), 7) is None
    await video_gen.cb_regen_video(callback("regen:video:91"), session, state, DB_USER, AsyncMock())
    paid.assert_not_awaited()
    quote.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatcher_supplies_db_user_and_quote_only_never_submits(monkeypatch):
    dp = Dispatcher()
    dp.callback_query.register(happywan.action, happywan.HappyWanFSM.compose)
    bot = Bot("123456:synthetic-token")
    session = object()
    quote = AsyncMock(return_value={"cost_credits": 10, "billable_seconds": 5, "can_run": True})
    runner = AsyncMock()
    monkeypatch.setattr(happywan, "happywan_quote_response", quote)
    monkeypatch.setattr(happywan, "create_happywan_job", runner)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    sent = AsyncMock()
    monkeypatch.setattr(Message, "answer", sent)
    state = dp.fsm.get_context(bot=bot, chat_id=33, user_id=33)
    try:
        await state.set_state(happywan.HappyWanFSM.compose)
        await state.set_data({
            "intent": "fixture-current-intent", "prompt": "Move the image",
            "draft": HappyWanInput(scenario="reference", duration=5).model_dump(),
        })
        await dp.feed_update(bot, Update(update_id=1, callback_query=callback("hw:quote")),
                             db_user=DB_USER, session=session)
        quote.assert_awaited_once()
        assert quote.await_args.args[-1] is DB_USER
        assert buttons(sent.await_args.kwargs["reply_markup"]) == ["hw:go:fixture-current-intent"]
        await dp.feed_update(bot, Update(update_id=2, callback_query=callback("hw:go:old-intent")),
                             db_user=DB_USER, session=session)
        runner.assert_not_awaited()
    finally:
        await bot.session.close()
        await dp.storage.close()


@pytest.mark.asyncio
async def test_public_repeat_exposes_only_bound_curated_trend_without_other_owner_inputs(monkeypatch):
    from fastapi import HTTPException

    from api import happywan_canary_access
    from core.config import settings
    from db import happywan_trend_repository

    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://example.test")
    auth = AsyncMock(return_value=(object(), None))
    bound = AsyncMock(return_value=object())
    monkeypatch.setattr(happywan_canary_access, "authorized_trend", auth)
    monkeypatch.setattr(happywan_trend_repository, "load_bound_public_trend", bound)
    gen = SimpleNamespace(
        id=91, user_id=8, model="happywan", status=GenerationStatus.done,
        input_params={"hidden_prompt": True, "happywan_curated": {"trend_id": 25, "reader_assets": {"1": "private"}}},
    )
    session, call = object(), callback("feed:use:91")
    original = InlineKeyboardMarkup(inline_keyboard=[])
    markup = await happywan.with_repeat_entry(original, call, session, DB_USER, gen)
    item = markup.inline_keyboard[0][0]
    assert item.url == "https://example.test/app?service=happywan&trend=25"
    assert item.callback_data is None
    auth.assert_awaited_once_with(session, DB_USER, 25)
    bound.assert_awaited_once_with(session, 25)
    bound.side_effect = HTTPException(404, "not published")
    assert await happywan.with_repeat_entry(original, call, session, DB_USER, gen) is original


@pytest.mark.asyncio
async def test_owner_curated_history_repeat_reopens_valid_studio_without_native_launch(monkeypatch):
    from api import happywan_canary_access
    from core.config import settings
    from db import happywan_trend_repository

    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://example.test")
    monkeypatch.setattr(happywan_canary_access, "authorized_trend", AsyncMock(return_value=(object(), None)))
    monkeypatch.setattr(happywan_trend_repository, "load_bound_public_trend", AsyncMock())
    gen = SimpleNamespace(
        id=91, user_id=7, model="happywan", status=GenerationStatus.done, prompt="hidden fixture",
        input_params={"hidden_prompt": True, "happywan_curated": {"trend_id": 25}},
    )
    monkeypatch.setattr(happywan.repo, "get_generation_by_id", AsyncMock(return_value=gen))
    sent = AsyncMock()
    monkeypatch.setattr(Message, "answer", sent)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    job, state = AsyncMock(), AsyncMock()
    monkeypatch.setattr(happywan, "create_happywan_job", job)
    await video_gen.cb_regen_video(callback("regen:video:91"), object(), state, DB_USER, AsyncMock())
    assert sent.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url == (
        "https://example.test/app?service=happywan&trend=25&from_generation=91"
    )
    state.clear.assert_not_awaited()
    job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", (True, False))
async def test_happywan_feed_routes_without_legacy_repeat_state(monkeypatch, authorized):
    call = AsyncMock()
    call.data = "feed:use:42"
    call.message.chat.type = ChatType.PRIVATE
    state = AsyncMock()
    source = SimpleNamespace(model="happywan", id=42)
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr(feed, "safe_answer_callback", AsyncMock())
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(happywan, "own_repeat_recipe", lambda *args: authorized)
    monkeypatch.setattr(happywan, "_curated_repeat_url", AsyncMock(return_value=None))
    await feed.cb_feed_use(call, object(), SimpleNamespace(id=1), state)
    state.clear.assert_not_awaited()
    state.set_state.assert_not_awaited()
    state.update_data.assert_not_awaited()
    if authorized:
        assert buttons(call.message.answer.await_args.kwargs["reply_markup"]) == ["hw:feed:42"]
    else:
        call.message.answer.assert_not_awaited()
        call.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_other_author_feed_only_opens_authorized_form(monkeypatch):
    from fastapi import HTTPException

    from api import happywan_feed
    from core.config import settings

    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://example.test")
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    grant = AsyncMock(return_value=object())
    monkeypatch.setattr(happywan_feed, "load_feed", grant)
    gen = SimpleNamespace(id=91, user_id=8, model="happywan", is_public_feed=True,
                          status=GenerationStatus.done, input_params={})
    markup = InlineKeyboardMarkup(inline_keyboard=[])
    session = object()
    result = await happywan.with_repeat_entry(markup, callback("feed:use:91"), session, DB_USER, gen)
    grant.assert_awaited_once_with(session, -91)
    assert result.inline_keyboard[0][0].url == "https://example.test/app?service=happywan&feed_generation=91&feed=91"
    grant.side_effect = HTTPException(404)
    assert not (await happywan.with_repeat_entry(
        InlineKeyboardMarkup(inline_keyboard=[]), callback("feed:use:91"), session, DB_USER, gen,
    )).inline_keyboard
