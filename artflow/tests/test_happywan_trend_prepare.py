from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api import happywan_canary_access as canary_access
from api import happywan_trend_admin as admin
from api import happywan_trend_public as public
from api.happywan_trend_recipe import TrendRecipe


@pytest.mark.asyncio
async def test_open_dark_trend_does_not_read_or_expose_recipe(monkeypatch):
    monkeypatch.setattr(canary_access, "happywan_is_open", AsyncMock(return_value=False))
    monkeypatch.setattr(canary_access, "active_canary", lambda: None)
    never = AsyncMock(side_effect=AssertionError("dark trend unexpectedly reachable"))
    monkeypatch.setattr(canary_access, "private_trend", never)
    monkeypatch.setattr(public, "load_bound_public_trend", never)
    with pytest.raises(HTTPException) as exc:
        await public.prepare_happywan_trend(50, object(), SimpleNamespace(id=8))
    assert exc.value.status_code == 404
    never.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_is_only_a_public_projection(monkeypatch):
    template = TrendRecipe.model_validate({
        "prompt": "Hidden alternate instructions", "options": {"duration": 3}, "slots": [],
    })
    monkeypatch.setattr(public, "authorized_trend", AsyncMock(return_value=(object(), None)))
    monkeypatch.setattr(public, "load_bound_public_trend", AsyncMock(return_value=SimpleNamespace(
        revision=2, recipe=template,
    )))
    monkeypatch.setattr(public, "trend_public_payload", lambda _: {"title": "Безопасное название"})
    out = await public.prepare_happywan_trend(50, object(), SimpleNamespace(id=8))
    assert out["requires_confirmation"] and out["owner_id"] == 8 and out["revision"] == 2
    assert "Hidden alternate instructions" not in str(out)


@pytest.mark.asyncio
async def test_publish_before_model_launch_does_not_mutate_draft(monkeypatch):
    monkeypatch.setattr(admin, "_require_admin", lambda _: None)
    monkeypatch.setattr(admin, "happywan_is_open", AsyncMock(return_value=False))
    lock = AsyncMock(side_effect=AssertionError("draft should not be mutated"))
    monkeypatch.setattr(admin, "_lock_draft", lock)
    with pytest.raises(HTTPException) as exc:
        await admin.publish_happywan_trend(50, object(), object(), object())
    assert exc.value.status_code == 403
    lock.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_cannot_restore_another_accounts_materials():
    fake_client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(user_id=99, model="happywan")))
    with pytest.raises(HTTPException) as exc:
        await public._restore_owned_inputs(fake_client, object(), owner_id=8, generation_id=23)
    assert exc.value.status_code == 404
