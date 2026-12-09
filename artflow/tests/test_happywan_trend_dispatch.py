from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api import happywan_curated_dispatch as worker
from api.happywan_curated_checkout import CURATED_PLACEHOLDER
from api.media_gateway import MediaProbe

FIXED = str(uuid4())
PLACEHOLDER = CURATED_PLACEHOLDER + FIXED
RECIPE = {
    "scenario": "reference", "duration": 3, "prompt": "Do @Video 1",
    "video_urls": [PLACEHOLDER],
}
RECEIPT = {"trend_id": 88, "revision": 4, "publication_assets": {FIXED: "a" * 64}}


@pytest.fixture
def mock_grant(monkeypatch):
    recipe = SimpleNamespace(slots=[SimpleNamespace(fixed_publication_asset=FIXED)])
    grant = SimpleNamespace(id=FIXED, trend_id=88, kind="video", digest="a" * 64, byte_size=10)
    bound = SimpleNamespace(recipe=recipe, fixed_assets={FIXED: grant})
    monkeypatch.setattr(worker, "_get_public_trend", AsyncMock())
    monkeypatch.setattr(worker, "load_bound_public_trend", AsyncMock(return_value=bound))
    monkeypatch.setattr(worker, "verify_private_publication_asset", AsyncMock(
        return_value=(Path("/private/testing-object"), MediaProbe(width=64, height=64, duration_seconds=2)),
    ))
    monkeypatch.setattr(worker, "_asset_secret", lambda: b"fixture")
    return grant


@pytest.mark.asyncio
async def test_curated_worker_mints_fetch_only_for_exact_grant(mock_grant):
    recipe = await worker.prepare_curated_dispatch(
        object(), generation_id=104, user_id=8, recipe=RECIPE, receipt=RECEIPT,
    )
    final = recipe["video_urls"][0]
    assert final.startswith(worker.settings.WEB_PUBLIC_URL + worker.FETCH_PREFIX + f"/104/{FIXED}?cap=")
    assert "/private/testing-object" not in final and PLACEHOLDER not in final
    assert RECIPE["video_urls"][0] == PLACEHOLDER


@pytest.mark.asyncio
async def test_curated_worker_rejects_changed_grant_without_minting_fetch(mock_grant, monkeypatch):
    mock_grant.digest = "b" * 64

    def unexpected(_):
        pytest.fail("Changed grant may not mint a private capability")

    monkeypatch.setattr(worker, "build_supplier_asset_url", unexpected)
    with pytest.raises(ValueError):
        await worker.prepare_curated_dispatch(
            object(), generation_id=104, user_id=8, recipe=RECIPE, receipt=RECEIPT,
        )
