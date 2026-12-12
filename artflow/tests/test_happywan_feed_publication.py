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


def test_telegram_happywan_feed_buttons_open_native_repeat_only_when_available():
    from bot.keyboards.feed import feed_card_kb

    def repeat_buttons(**kwargs):
        markup = feed_card_kb(8, index=0, **kwargs)
        return [button for row in markup.inline_keyboard for button in row
                if button.web_app is not None or "Повторить" in button.text]

    native, = repeat_buttons(happywan=True)
    assert native.text == "💬 Повторить в чате"
    assert native.callback_data == "hw:feed:8"
    assert native.url is None and native.web_app is None
    assert repeat_buttons(happywan=True, can_repeat=False) == []

    app, chat = repeat_buttons(happywan=False)
    assert app.web_app is not None and "remix=8" in app.web_app.url
    assert chat.callback_data == "feed:use:8"
