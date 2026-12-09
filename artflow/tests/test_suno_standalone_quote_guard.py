from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api import miniapp_routes


@pytest.mark.asyncio
async def test_studio_music_stale_quote_stops_before_reserve_or_provider(monkeypatch):
    resolver = AsyncMock(return_value=SimpleNamespace(model_key="suno/v5.5", credits=21.0, is_active=True))
    reserve = AsyncMock()
    reconcile = AsyncMock()
    monkeypatch.setattr(miniapp_routes, "_resolve_active_music_model", resolver)
    monkeypatch.setattr(miniapp_routes.repo, "spend_credits", reserve)
    monkeypatch.setattr(miniapp_routes, "_reconcile_user_active_generations", reconcile)
    data = miniapp_routes.MusicGenRequest.model_validate(
        {"model": "suno/v5.5", "prompt": "Synthetic", "quoted_credits": 20.0},
    )
    with pytest.raises(HTTPException) as exc:
        await miniapp_routes.create_music_generation(
            data, session=object(), user=SimpleNamespace(id=1, credits=2), surface="web",
        )
    assert exc.value.status_code == 409
    reserve.assert_not_awaited()
    reconcile.assert_not_awaited()


@pytest.mark.asyncio
async def test_studio_music_guarded_debit_rejection_reports_current_shortfall(monkeypatch):
    resolver = AsyncMock(return_value=SimpleNamespace(model_key="suno/v5.5", credits=20.0, is_active=True))
    reserve = AsyncMock(return_value=False)
    user = SimpleNamespace(id=1, credits=40)

    async def refresh(target, *, attribute_names):
        assert attribute_names == ["credits"]
        target.credits = 7.5

    session = SimpleNamespace(refresh=AsyncMock(side_effect=refresh))
    monkeypatch.setattr(miniapp_routes, "_resolve_active_music_model", resolver)
    monkeypatch.setattr(miniapp_routes.repo, "spend_credits", reserve)
    monkeypatch.setattr(miniapp_routes, "_reconcile_user_active_generations", AsyncMock())
    monkeypatch.setattr(miniapp_routes.repo, "count_user_active_generations", AsyncMock(return_value=0))
    data = miniapp_routes.MusicGenRequest.model_validate(
        {"model": "suno/v5.5", "prompt": "Synthetic", "quoted_credits": 20.0},
    )
    with pytest.raises(HTTPException) as exc:
        await miniapp_routes.create_music_generation(data, session=session, user=user, surface="web")
    assert exc.value.status_code == 402
    assert "12.5" in exc.value.detail
    reserve.assert_awaited_once_with(session, 1, 20.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [None, SimpleNamespace(model_key="suno/v5.5", credits=20.0, is_active=False)])
async def test_studio_music_rejects_disabled_model_even_at_default_quote(monkeypatch, route):
    resolver = AsyncMock(return_value=route)
    reserve = AsyncMock()
    reconcile = AsyncMock()
    monkeypatch.setattr(miniapp_routes, "_resolve_active_music_model", resolver)
    monkeypatch.setattr(miniapp_routes, "_resolve_music_credits", AsyncMock(return_value=20.0))
    monkeypatch.setattr(miniapp_routes.repo, "spend_credits", reserve)
    monkeypatch.setattr(miniapp_routes, "_reconcile_user_active_generations", reconcile)
    data = miniapp_routes.MusicGenRequest.model_validate(
        {"model": "suno/v5.5", "prompt": "Synthetic", "quoted_credits": 20.0},
    )
    with pytest.raises(HTTPException) as exc:
        await miniapp_routes.create_music_generation(
            data, session=object(), user=SimpleNamespace(id=1, credits=2), surface="web",
        )
    assert exc.value.status_code == 409
    reserve.assert_not_awaited()
    reconcile.assert_not_awaited()
