from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from bot.utils.deep_links import parse_start_payload


def test_share_start_is_not_referral():
    target = parse_start_payload("sharefeed_123")
    assert target.target_kind == "sharefeed"
    assert target.target_id == 123
    assert target.ref_code is None


def test_channel_repeat_markup_is_real_url():
    from bot.handlers.channel_share import repeat_markup

    button = repeat_markup("TestBot", 123, "Abc").inline_keyboard[0][0]
    assert button.url == "https://t.me/TestBot?start=ref_Abc__feed_123"
    assert button.web_app is None
    assert button.style == "danger"
    payload = parse_qs(urlsplit(button.url).query)["start"][0]
    assert len(payload) <= 64
    target = parse_start_payload(payload)
    assert (target.ref_code, target.target_kind, target.target_id) == ("Abc", "feed", 123)


@pytest.mark.asyncio
async def test_confirm_never_sends_twice_and_uses_video_geometry(monkeypatch):
    from bot.handlers import channel_share as cs

    draft = {"generation_id": 123, "source_url": "https://example.test/a.mp4", "medium": "video",
             "file_id": "telegram-file", "channel_id": -10012, "caption": "Описание", "width": 720, "height": 1280}
    bot = AsyncMock()
    session = AsyncMock()
    user = SimpleNamespace(tg_id=77, referral_code="Abc")
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=77), from_user=SimpleNamespace(id=1), answer=AsyncMock())
    call = SimpleNamespace(message=message, from_user=SimpleNamespace(id=77), bot=bot, data="cs:send:"+"a"*32, answer=AsyncMock())
    monkeypatch.setattr(cs, "_private_callback", lambda _: True)
    monkeypatch.setattr(cs, "_load", AsyncMock(return_value=draft))
    monkeypatch.setattr(cs, "_live", AsyncMock(return_value=True))
    monkeypatch.setattr(cs, "_can_publish", AsyncMock(return_value=True))
    monkeypatch.setattr(cs, "_take", AsyncMock(side_effect=[draft, None]))
    monkeypatch.setattr(cs.repo, "increment_feed_share", AsyncMock())
    bot.get_me.return_value = SimpleNamespace(username="TestBot")
    await cs.confirm_share(call, session, user, AsyncMock())
    await cs.confirm_share(call, session, user, AsyncMock())
    assert bot.send_video.await_count == 1
    kwargs = bot.send_video.await_args.kwargs
    assert kwargs["video"] == "telegram-file" and kwargs["width"] == 720 and kwargs["height"] == 1280
    assert kwargs["reply_markup"].inline_keyboard[0][0].url.startswith("https://t.me/TestBot?start=")
    assert bot.send_photo.await_count == 0


@pytest.mark.asyncio
async def test_unpublished_work_cannot_open_private_draft(monkeypatch):
    from bot.handlers import channel_share as cs

    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=77), answer=AsyncMock())
    monkeypatch.setattr(cs.repo, "get_public_feed_generation", AsyncMock(return_value=None))
    store = AsyncMock()
    monkeypatch.setattr(cs, "_store", store)
    assert not await cs.offer_channel_share(message, AsyncMock(), AsyncMock(), 77, 123)
    store.assert_not_awaited()
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_channel_rights_checked_for_bot_and_user():
    from bot.handlers import channel_share as cs

    bot = AsyncMock()
    bot.id = 1
    admin = SimpleNamespace(status="administrator", can_post_messages=True)
    no_rights = SimpleNamespace(status="administrator", can_post_messages=False)
    bot.get_chat_member.side_effect = [admin, no_rights]
    assert not await cs._can_publish(bot, 77, -10012)
    assert bot.get_chat_member.await_count == 2
    bot.get_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_or_unknown_delivery_is_never_retried(monkeypatch):
    from bot.handlers import channel_share as cs

    draft = {"generation_id": 123, "source_url": "https://example.test/a.jpg", "medium": "photo",
             "file_id": "telegram-file", "channel_id": -10012, "caption": "Описание"}
    bot = AsyncMock()
    bot.get_me.return_value = SimpleNamespace(username="TestBot")
    bot.send_photo.side_effect = TimeoutError()
    message = SimpleNamespace(answer=AsyncMock())
    call = SimpleNamespace(message=message, bot=bot, data="cs:send:"+"a"*32, answer=AsyncMock())
    user = SimpleNamespace(tg_id=77, referral_code=None)
    monkeypatch.setattr(cs, "_private_callback", lambda _: True)
    monkeypatch.setattr(cs, "_load", AsyncMock(side_effect=[draft, None]))
    monkeypatch.setattr(cs, "_live", AsyncMock(return_value=True))
    monkeypatch.setattr(cs, "_can_publish", AsyncMock(return_value=True))
    monkeypatch.setattr(cs, "_take", AsyncMock(return_value=draft))
    engagement = AsyncMock()
    monkeypatch.setattr(cs.repo, "increment_feed_share", engagement)
    for _ in range(2):
        await cs.confirm_share(call, AsyncMock(), user, AsyncMock())
    assert bot.send_photo.await_count == 1
    assert "мог появиться" in message.answer.await_args.args[0]
    engagement.assert_not_awaited()


@pytest.mark.asyncio
async def test_caption_edit_reuses_confirmed_preview_and_does_not_send(monkeypatch):
    from bot.handlers import channel_share as cs

    draft = {"generation_id": 123, "medium": "photo", "file_id": "existing"}
    bot = AsyncMock()
    bot.id = 1
    message = SimpleNamespace(bot=bot, text="Новая подпись", answer=AsyncMock(),
                              reply_to_message=SimpleNamespace(message_id=5, from_user=SimpleNamespace(id=1)))
    user = SimpleNamespace(tg_id=77, referral_code=None)
    monkeypatch.setattr(cs, "_take", AsyncMock(return_value=draft))
    preview = AsyncMock()
    monkeypatch.setattr(cs, "_preview", preview)
    await cs.edited_caption(message, AsyncMock(), AsyncMock(), user)
    assert preview.await_args.args[-1] == {**draft, "caption": "Новая подпись"}
    bot.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_selected_channel_creates_private_preview_not_channel_post(monkeypatch):
    from bot.handlers import channel_share as cs

    draft = {"generation_id": 123, "source_url": "https://example.test/a.jpg", "medium": "photo", "caption": "Описание"}
    user = SimpleNamespace(tg_id=77, referral_code="Abc")
    bot = AsyncMock()
    result = SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")], edit_reply_markup=AsyncMock())
    bot.send_photo.return_value = result
    bot.get_me.return_value = SimpleNamespace(username="TestBot")
    message = SimpleNamespace(bot=bot, answer=AsyncMock(), chat_shared=SimpleNamespace(request_id=5, chat_id=-10012))
    monkeypatch.setattr(cs, "_take", AsyncMock(return_value=draft))
    monkeypatch.setattr(cs, "_can_publish", AsyncMock(return_value=True))
    monkeypatch.setattr(cs, "_live", AsyncMock(return_value=True))
    monkeypatch.setattr(cs, "_preview_media", AsyncMock(return_value=("https://example.test/a.jpg", {})))
    store = AsyncMock(return_value=True)
    monkeypatch.setattr(cs, "_store", store)
    await cs.channel_selected(message, AsyncMock(), AsyncMock(), user)
    assert bot.send_photo.await_count == 1
    assert bot.send_photo.await_args.kwargs["chat_id"] == 77
    assert store.await_args.args[-1]["channel_id"] == -10012
    markup = result.edit_reply_markup.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].url == "https://t.me/TestBot?start=ref_Abc__feed_123"
    assert markup.inline_keyboard[-1][0].callback_data.startswith("cs:send:")


@pytest.mark.parametrize("ref", [None, "", "invalid/ref"])
def test_channel_repeat_markup_preserves_target_without_referral(ref):
    from bot.handlers.channel_share import repeat_markup

    button = repeat_markup("@TestBot", 123, ref).inline_keyboard[0][0]
    assert button.url == "https://t.me/TestBot?start=feed_123"


@pytest.mark.asyncio
async def test_channel_repeat_url_routes_to_the_exact_feed_card(monkeypatch):
    from bot.handlers import feed, start
    from bot.handlers.channel_share import repeat_markup

    url = repeat_markup("TestBot", 123, "Abc").inline_keyboard[0][0].url
    payload = parse_qs(urlsplit(url).query)["start"][0]
    message = SimpleNamespace(text=f"/start {payload}", answer=AsyncMock())
    session = AsyncMock()
    state = AsyncMock()
    db_user = SimpleNamespace(id=77)
    generation = SimpleNamespace(id=123)
    monkeypatch.setattr(start.repo, "get_generation_by_id", AsyncMock(return_value=generation))
    monkeypatch.setattr(start, "repair_generation_primary_result_url", AsyncMock())
    show = AsyncMock()
    monkeypatch.setattr(feed, "show_feed_card_by_id", show)
    await start.cmd_start(message, db_user, state, session)
    show.assert_awaited_once_with(message=message, session=session, gen_id=123)
    state.clear.assert_awaited_once()
    message.answer.assert_not_awaited()

def test_channel_repeat_link_is_within_telegram_payload_limit():
    from bot.handlers.channel_share import repeat_markup

    ref = "A" * 32
    generation_id = 10**18 - 1
    url = repeat_markup("TestBot", generation_id, ref).inline_keyboard[0][0].url
    payload = parse_qs(urlsplit(url).query)["start"][0]
    assert len(payload) <= 64
    target = parse_start_payload(payload)
    assert (target.ref_code, target.target_kind, target.target_id) == (ref, "feed", generation_id)


def test_opened_feed_card_has_repeat_actions_for_the_exact_work():
    from bot.keyboards.feed import feed_card_kb

    markup = feed_card_kb(123, index=0, has_next=False)
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert any(button.web_app and button.web_app.url.endswith("/app?remix=123") for button in buttons)
    assert any(button.callback_data == "feed:use:123" for button in buttons)

@pytest.mark.parametrize("ref", ["A__Bc", "A__feed_2", "A__ref_B"])
def test_channel_repeat_link_keeps_urlsafe_referral_tokens(ref):
    from bot.handlers.channel_share import repeat_markup

    url = repeat_markup("TestBot", 123, ref).inline_keyboard[0][0].url
    payload = parse_qs(urlsplit(url).query)["start"][0]
    target = parse_start_payload(payload)
    assert (target.ref_code, target.target_kind, target.target_id) == (ref, "feed", 123)
