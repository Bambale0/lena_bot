import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.happywan_feed import source_recipe
from db.models import GenerationStatus


def source(**extra):
    recipe = dict(model="happywan", scenario="reference", duration=5, resolution="720p",
                  prompt="secret", image_urls=["https://private.example/test.jpg"])
    return SimpleNamespace(model="happywan", status=GenerationStatus.done, result_url="output",
                           user_id=7, input_params=json.dumps(dict(happywan_recipe=recipe, **extra)))


def test_projection():
    recipe = source_recipe(source(), 7)
    assert recipe.public()["slots"][0]["replaceable"]
    assert "secret" not in str(recipe.public())
    assert "private" not in str(recipe.model_dump())


@pytest.mark.parametrize("record,actor", [(source(), 8), (source(hidden_prompt=True), 7),
                                          (source(happywan_curated={}), 7)])
def test_no_implicit_grant(record, actor):
    with pytest.raises(HTTPException):
        source_recipe(record, actor)


def test_compact_gallery_routes_to_native_repeat_without_prompt():
    from api.web.feed import _compact_feed_payload

    assert _compact_feed_payload({"id": 8, "model": "happywan", "prompt": "private",
                                  "input_params": "secret"}) == {"id": 8, "model": "happywan"}


@pytest.mark.asyncio
async def test_public_happywan_without_grant_uses_only_viewer_replacements(monkeypatch):
    from unittest.mock import AsyncMock

    from api import happywan_feed as feed

    gen = source()
    gen.is_public_feed = True
    old = SimpleNamespace(recipe=None, revision=2, owner_id=7, grants={"_feed_unpublished": True})
    rows = AsyncMock(side_effect=[(gen, None), (gen, old), (gen, old)])
    monkeypatch.setattr(feed, "_rows", rows)
    first = await feed.load_feed(None, -8, 1)
    assert first.recipe.public()["slots"] == [
        {"id": "image_1", "kind": "image", "title": "Фото 1", "replaceable": True, "required": True}
    ]
    assert not first.fixed_assets and not first.recipe.options.image_urls
    with pytest.raises(HTTPException) as stale:
        await feed.load_feed(None, -8, 1)
    assert stale.value.status_code == 409
    assert (await feed.load_feed(None, -8, 3)).revision == 3


@pytest.mark.asyncio
async def test_unpublished_hidden_and_opted_out_remain_closed(monkeypatch):
    from unittest.mock import AsyncMock

    from api import happywan_feed as feed

    hidden = source(hidden_prompt=True)
    hidden.is_public_feed = True
    unpublished = source()
    unpublished.is_public_feed = False
    public = source()
    public.is_public_feed = True
    opted_out = SimpleNamespace(recipe=None, revision=2, owner_id=7, grants={})
    monkeypatch.setattr(feed, "_rows", AsyncMock(side_effect=[
        (unpublished, None), (hidden, None), (public, opted_out),
    ]))
    for _ in range(3):
        with pytest.raises(HTTPException):
            await feed.load_feed(None, -8)


def test_telegram_happywan_feed_buttons_offer_bot_and_app_when_available():
    from bot.keyboards.feed import feed_card_kb
    from core.config import settings

    def repeat_buttons(**kwargs):
        markup = feed_card_kb(8, index=0, **kwargs)
        return [button for row in markup.inline_keyboard for button in row
                if button.web_app is not None or "Повторить" in button.text]

    native, miniapp = repeat_buttons(happywan=True)
    assert native.text == "Повторить в боте"
    assert miniapp.text == "Повторить в приложении"
    assert miniapp.web_app.url == f"{settings.WEB_PUBLIC_URL.rstrip('/')}/app?remix=8"
    assert miniapp.callback_data is None
    assert native.callback_data == "hw:feed:8"
    assert native.url is None and native.web_app is None
    assert repeat_buttons(happywan=True, can_repeat=False) == []

    app, chat = repeat_buttons(happywan=False)
    assert app.web_app is not None and "remix=8" in app.web_app.url
    assert chat.callback_data == "feed:use:8"


def derived(generation_id=9, parent_id=8):
    gen = source(hidden_prompt=True, happywan_curated={
        "trend_id": -parent_id, "source_feed_gen_id": parent_id, "revision": 1,
        "reader_assets": {"image_1": "private-reader-handle"},
    })
    gen.id = generation_id
    gen.source_feed_gen_id = parent_id
    gen.is_public_feed = True
    return gen


@pytest.mark.asyncio
async def test_public_repeat_chain_keeps_private_prompt_and_requires_new_media(monkeypatch):
    from unittest.mock import AsyncMock

    from api import happywan_feed as feed

    original = source()
    original.id = 8
    original.is_public_feed = True
    first = derived()
    second = derived(10, 9)
    rows = {8: (original, None), 9: (first, None), 10: (second, None)}
    async def lookup(session, generation_id, lock=False):
        return rows[generation_id]
    monkeypatch.setattr(feed, "_rows", AsyncMock(side_effect=lookup))
    bound = await feed.load_feed(None, -10, 1)
    assert bound.trend_id == -10 and bound.revision == 1
    assert not bound.fixed_assets and not bound.recipe.options.image_urls
    assert bound.recipe.public()["slots"] == [
        {"id": "image_1", "kind": "image", "title": "Фото 1", "replaceable": True, "required": True}
    ]
    assert "secret" not in str(bound.recipe.public())
    assert "private" not in str(bound.recipe.model_dump())


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["withdrawn", "opted_out", "invalid_receipt"])
async def test_repeat_chain_respects_publication_and_receipt(monkeypatch, blocked):
    from unittest.mock import AsyncMock

    from api import happywan_feed as feed

    original = source()
    original.id = 8
    original.is_public_feed = blocked != "withdrawn"
    child = derived()
    row = None
    if blocked == "opted_out":
        row = SimpleNamespace(recipe=None, revision=2, owner_id=7, grants={})
    if blocked == "invalid_receipt":
        params = json.loads(child.input_params)
        params["happywan_curated"]["trend_id"] = -123
        child.input_params = json.dumps(params)
    async def lookup(session, generation_id, lock=False):
        return {8: (original, row), 9: (child, None)}[generation_id]
    monkeypatch.setattr(feed, "_rows", AsyncMock(side_effect=lookup))
    with pytest.raises(HTTPException):
        await feed.load_feed(None, -9)


@pytest.mark.asyncio
async def test_happywan_share_keeps_bot_referral_and_offers_miniapp(monkeypatch):
    from unittest.mock import AsyncMock

    from bot.handlers import feed

    gen = SimpleNamespace(id=8, model="happywan")
    monkeypatch.setattr(feed.repo, "increment_feed_share", AsyncMock(return_value=gen))
    eligible = AsyncMock(return_value=True)
    monkeypatch.setattr(feed, "_happywan_card_can_repeat", eligible)
    call, bot = AsyncMock(), AsyncMock()
    call.data = "feed:share:8"
    bot.get_me.return_value = SimpleNamespace(username="apix_test_bot")
    await feed.cb_feed_share(call, AsyncMock(), SimpleNamespace(referral_code="abc"), bot)
    first, second, *_ = call.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert first[0].url == "https://t.me/apix_test_bot?start=ref_abc__feed_8"
    assert second[0].web_app.url.endswith("/app?remix=8")

    eligible.return_value = False
    await feed.cb_feed_share(call, AsyncMock(), SimpleNamespace(referral_code="abc"), bot)
    rows = call.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert not any(button.web_app for row in rows for button in row)
