import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from api.happywan_launch import HappyWanQuote
from core import happywan_canary as qa
from core.happywan_billing import calculate_reserve

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
DIGEST = qa.CANARY_VIDEO_SHA256
RAW = {
    "trial_id": str(uuid4()), "owner_id": 41, "telegram_id": 142, "trend_id": 236,
    "video_sha256": DIGEST, "max_provider_rate_rub": "3.063125", "expires_at": (NOW + timedelta(hours=1)).isoformat(),
}
RECIPE = {
    "scenario": "reference", "prompt": qa.CANARY_PROMPT, "duration": 2, "resolution": "480p",
    "generate_audio": False, "video_urls": ["https://example.invalid/synthetic"],
}
QUOTE = HappyWanQuote(calculate_reserve(rate=2, output_seconds=2, input_video_seconds=(2,)),
                      "happywan__resolution=480p", (2,))


@pytest.mark.parametrize("env", ["", "not a scope", json.dumps({**RAW, "owner_id": "41"}),
                                json.dumps({**RAW, "expires_at": "2027-01-01T00:00:00"}),
                                json.dumps({**RAW, "video_sha256": "b" * 64})])
def test_canary_is_off_with_empty_invalid_or_naive_configuration(monkeypatch, env):
    monkeypatch.setattr(qa.settings, "HAPPYWAN_CANARY_SCOPE", env)
    assert qa.active_canary(NOW) is None


def test_scope_is_bound_to_both_qa_ids_one_trend_and_expiration(monkeypatch):
    monkeypatch.setattr(qa.settings, "HAPPYWAN_CANARY_SCOPE", json.dumps(RAW))
    scope = qa.active_canary(NOW)
    assert scope.allows(SimpleNamespace(id=41, tg_id=142), 236)
    assert not scope.allows(SimpleNamespace(id=42, tg_id=142), 236)
    assert not scope.allows(SimpleNamespace(id=41, tg_id=143), 236)
    assert not scope.allows(SimpleNamespace(id=41, tg_id=142), 235)
    assert qa.active_canary(NOW + timedelta(hours=1)) is None
    assert qa.active_canary(NOW - timedelta(hours=3)) is None


def test_only_the_synthetic_fixture_and_8_credit_quote_are_allowed():
    scope = qa.CanaryScope.model_validate(RAW)
    qa.enforce_canary_scenario(scope, RECIPE, QUOTE, {"fixed": DIGEST})
    for change in ({"duration": 3}, {"resolution": "1080p"}, {"prompt": "another input"},
                   {"audio_urls": ["https://example.invalid/audio"]}, {"generate_audio": True}):
        with pytest.raises(ValueError):
            qa.enforce_canary_scenario(scope, {**RECIPE, **change}, QUOTE, {"fixed": DIGEST})
    with pytest.raises(ValueError):
        qa.enforce_canary_scenario(scope, RECIPE, QUOTE, {"fixed": "b" * 64})


@pytest.mark.asyncio
async def test_exact_qa_dark_scope_cannot_be_used_by_other_users_or_when_public(monkeypatch):
    from unittest.mock import AsyncMock

    from api import happywan_canary_access as acl
    from api.happywan_contract import HAPPYWAN_MODEL

    scope = qa.CanaryScope.model_validate(RAW)
    monkeypatch.setattr(acl, "active_canary", lambda: scope)
    monkeypatch.setattr(acl.settings, "NEIRONYCH_API_KEY", "fixture")
    rows = [SimpleNamespace(model_key=key, credits=2, gen_type="video", is_active=(key != HAPPYWAN_MODEL))
            for key in acl.HAPPYWAN_TARIFF_KEYS]
    session = SimpleNamespace(scalars=AsyncMock(return_value=rows))
    assert await acl.canary_scope_for(session, SimpleNamespace(id=42, tg_id=142), 236) is None
    session.scalars.assert_not_awaited()
    assert await acl.canary_scope_for(session, SimpleNamespace(id=41, tg_id=142), 236) == scope
    rows[0].is_active = True
    assert await acl.canary_scope_for(session, SimpleNamespace(id=41, tg_id=142), 236) is None


@pytest.mark.asyncio
async def test_canary_current_rate_uses_get_only_exact_origin_and_rejects_price_increase():
    from decimal import Decimal

    import httpx

    from api.happywan_canary_provider import API_ORIGIN, require_current_canary_rate

    calls = []

    def fixture(request):
        calls.append((request.method, request.url.path))
        assert request.headers["authorization"] == "Bearer fixture-only"
        return httpx.Response(200, json=[{
            "model_slug": "happywan", "resolution": "480p", "mode": "default",
            "billing_unit": "second", "price_rub": "3.063125",
        }])

    transport = httpx.MockTransport(fixture)
    async with httpx.AsyncClient(base_url=API_ORIGIN, transport=transport) as client:
        assert await require_current_canary_rate(client, "fixture-only", Decimal("3.063125")) == Decimal("3.063125")
        with pytest.raises(ValueError):
            await require_current_canary_rate(client, "fixture-only", Decimal("3.06"))
    async with httpx.AsyncClient(base_url="https://example.invalid", transport=transport) as client:
        with pytest.raises(ValueError):
            await require_current_canary_rate(client, "fixture-only", Decimal("3.063125"))
    assert calls == [("GET", "/api/v1/catalog/pricing/me")] * 2
