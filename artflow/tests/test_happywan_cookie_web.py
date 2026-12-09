from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.miniapp_routes import VideoGenRequest
from api.web import generations


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [generations.quote_video, generations.generate_video])
async def test_cookie_owner_change_cannot_quote_or_submit(route, monkeypatch):
    proxy = AsyncMock(return_value=object())
    monkeypatch.setattr(generations, "_call_miniapp", proxy)
    user = SimpleNamespace(id=7)
    body = VideoGenRequest(model="happywan", prompt="Scene", happywan_owner_id=8)
    denied = await route(body, session=object(), user=user)
    assert denied.status_code == 409
    proxy.assert_not_awaited()
    body.happywan_owner_id = 7
    await route(body, session=object(), user=user)
    proxy.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_browser_video_quote_unchanged(monkeypatch):
    proxy = AsyncMock(return_value=object())
    monkeypatch.setattr(generations, "_call_miniapp", proxy)
    body = VideoGenRequest(model="veo3", prompt="Scene")
    await generations.quote_video(body, session=object(), user=SimpleNamespace(id=7))
    proxy.assert_awaited_once()
