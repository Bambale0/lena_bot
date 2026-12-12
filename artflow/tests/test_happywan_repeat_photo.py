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
    quote = AsyncMock(return_value={"cost_credits": 10, "billable_seconds": 5, "can_run": True})
    job = AsyncMock()
    monkeypatch.setattr(happywan, "happywan_quote_response", quote)
    monkeypatch.setattr(happywan, "create_happywan_job", job)
    state = AsyncMock()
    state.get_data.side_effect = lambda: state.set_data.await_args.args[0]
    await happywan.animate_own_photo(callback("hw:animate:81"), object(), DB_USER, state)
    draft = state.set_data.await_args.args[0]["draft"]
    assert draft["scenario"] == "reference" and draft["image_urls"] == [upload.return_value["url"]]
    upload.assert_awaited_once_with(b"synthetic-photo", "source.png", user_id=7)
    quote.assert_awaited()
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
    paid = AsyncMock()
    quote = AsyncMock(return_value={"cost_credits": 10, "billable_seconds": 5, "can_run": True})
    monkeypatch.setattr(happywan, "create_happywan_job", paid)
    monkeypatch.setattr(happywan, "happywan_quote_response", quote)
    state = AsyncMock()
    state.get_data.side_effect = lambda: state.set_data.await_args.args[0]
    markup = InlineKeyboardMarkup(inline_keyboard=[])
    call, session = callback("hw:repeat:91"), object()
    assert buttons(await happywan.with_repeat_entry(markup, call, session, DB_USER, gen)) == ["hw:repeat:91"]
    assert buttons(await happywan.with_repeat_entry(markup, call, session, SimpleNamespace(id=8), gen)) == []
    await happywan.repeat_public_own_happywan(call, session, DB_USER, state)
    draft = state.set_data.await_args.args[0]
    assert draft["prompt"] == recipe["prompt"] and draft["draft"]["duration"] == 7
    assert draft["draft"]["image_urls"] == recipe["image_urls"] and "quote" not in draft
    paid.assert_not_awaited()
    quote.assert_awaited()
    assert happywan.own_repeat_recipe(SimpleNamespace(**{**vars(gen), "source_feed_gen_id": 121}), 7) is None
    await video_gen.cb_regen_video(callback("regen:video:91"), session, state, DB_USER, AsyncMock())
    paid.assert_not_awaited()
    quote.assert_awaited()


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
        assert not any(item.startswith(("hw:go:", "hw:quote")) for item in buttons(sent.await_args.kwargs["reply_markup"]))
        await dp.feed_update(bot, Update(update_id=2, callback_query=callback("hw:go:old-intent")),
                             db_user=DB_USER, session=session)
        runner.assert_not_awaited()
    finally:
        await bot.session.close()
        await dp.storage.close()


@pytest.mark.asyncio
async def test_private_foreign_curated_receipt_cannot_open_repeat(monkeypatch):
    from api import happywan_canary_access
    from db import happywan_trend_repository

    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    auth, bound = AsyncMock(), AsyncMock()
    monkeypatch.setattr(happywan_canary_access, "authorized_trend", auth)
    monkeypatch.setattr(happywan_trend_repository, "load_bound_public_trend", bound)
    gen = SimpleNamespace(
        id=91, user_id=8, model="happywan", status=GenerationStatus.done,
        input_params={"hidden_prompt": True, "happywan_curated": {"trend_id": 25, "reader_assets": {"1": "private"}}},
    )
    original = InlineKeyboardMarkup(inline_keyboard=[])
    assert await happywan.with_repeat_entry(original, callback("feed:use:91"), object(), DB_USER, gen) is original
    auth.assert_not_awaited()
    bound.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_curated_history_repeat_reopens_native_form_without_launch(monkeypatch):
    from api import happywan_canary_access, happywan_trend_public
    from api.happywan_trend_recipe import TrendRecipe
    from db import happywan_trend_repository

    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(happywan_canary_access, "authorized_trend", AsyncMock(return_value=(object(), None)))
    recipe = TrendRecipe(prompt="hidden fixture", options=HappyWanInput(duration=5), slots=())
    bound = SimpleNamespace(trend_id=25, revision=2, recipe=recipe)
    monkeypatch.setattr(happywan_trend_repository, "load_bound_public_trend", AsyncMock(return_value=bound))
    restore = AsyncMock(return_value={})
    monkeypatch.setattr(happywan_trend_public, "_restore_owned_inputs", restore)
    gen = SimpleNamespace(
        id=91, user_id=7, model="happywan", status=GenerationStatus.done, prompt="hidden fixture",
        input_params={"hidden_prompt": True, "happywan_curated": {"trend_id": 25}},
    )
    monkeypatch.setattr(happywan.repo, "get_generation_by_id", AsyncMock(return_value=gen))
    sent = AsyncMock()
    monkeypatch.setattr(Message, "answer", sent)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    job, state = AsyncMock(), AsyncMock()
    state.get_data.side_effect = lambda: state.set_data.await_args.args[0]
    monkeypatch.setattr(happywan, "create_happywan_job", job)
    admit = AsyncMock()
    monkeypatch.setattr(happywan_trend_public, "admit_happywan_trend", admit)
    monkeypatch.setattr(happywan_trend_public, "quote_happywan_trend",
                        AsyncMock(return_value={"cost_credits": 10, "billable_seconds": 5, "can_run": True}))
    await video_gen.cb_regen_video(callback("regen:video:91"), object(), state, DB_USER, AsyncMock())
    state.set_state.assert_awaited_once_with(happywan.HappyWanFSM.curated)
    assert state.set_data.await_args.args[0]["source"] == 25
    assert "hidden fixture" not in repr(state.set_data.await_args)
    assert any(item.startswith("hwc:run:") for item in buttons(sent.await_args.kwargs["reply_markup"]))
    restore.assert_awaited_once()
    job.assert_not_awaited()
    admit.assert_not_awaited()


@pytest.mark.asyncio
async def test_denied_happywan_feed_repeat_does_not_change_state(monkeypatch):
    from fastapi import HTTPException

    from api import happywan_feed

    state = AsyncMock()
    source = SimpleNamespace(model="happywan", id=42, user_id=8, is_public_feed=True,
                             status=GenerationStatus.done, input_params={})
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(happywan_feed, "load_feed", AsyncMock(side_effect=HTTPException(404)))
    answer, sent = AsyncMock(), AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    monkeypatch.setattr(Message, "answer", sent)
    await feed.cb_feed_use(callback("feed:use:42"), object(), DB_USER, state)
    state.clear.assert_not_awaited()
    state.set_state.assert_not_awaited()
    sent.assert_not_awaited()
    answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_other_author_feed_only_opens_authorized_form(monkeypatch):
    from fastapi import HTTPException

    from api import happywan_feed

    monkeypatch.setattr(happywan, "happywan_is_open", AsyncMock(return_value=True))
    grant = AsyncMock(return_value=SimpleNamespace(trend_id=-91))
    monkeypatch.setattr(happywan_feed, "load_feed", grant)
    gen = SimpleNamespace(id=91, user_id=8, model="happywan", is_public_feed=True,
                          status=GenerationStatus.done, input_params={})
    markup = InlineKeyboardMarkup(inline_keyboard=[])
    session = object()
    result = await happywan.with_repeat_entry(markup, callback("feed:use:91"), session, DB_USER, gen)
    grant.assert_awaited_once_with(session, -91)
    assert result.inline_keyboard[0][0].callback_data == "hw:feed:91"
    assert result.inline_keyboard[0][0].url is None
    grant.side_effect = HTTPException(404)
    assert not (await happywan.with_repeat_entry(
        InlineKeyboardMarkup(inline_keyboard=[]), callback("feed:use:91"), session, DB_USER, gen,
    )).inline_keyboard
