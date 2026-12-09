from decimal import Decimal

import pytest

from api.happywan_launch import get_happywan_quote
from api.media_gateway import MediaKind

PRIVATE = "https://example.invalid/apix-happywan-publications/fixture"


@pytest.mark.asyncio
async def test_fixed_video_seconds_are_counted_but_not_accepted_as_client_urls():
    from types import SimpleNamespace

    async def rates(keys):
        return [SimpleNamespace(model_key=key, credits=2, is_active=True, gen_type="video") for key in keys]

    recipe = {"scenario": "reference", "duration": 3, "prompt": "Make @Video 1 move", "video_urls": [PRIVATE]}
    with pytest.raises(ValueError):
        await get_happywan_quote(get_model_costs=rates, user_id=5, recipe=recipe)
    quote = await get_happywan_quote(
        get_model_costs=rates, user_id=5, recipe=recipe,
        verified_publication_media={PRIVATE: (MediaKind.VIDEO, 2.4)},
    )
    assert quote.reserve.billed_seconds == Decimal("5.40")
    assert quote.reserve.credits == Decimal("10.800000")
    with pytest.raises(ValueError):
        await get_happywan_quote(
            get_model_costs=rates, user_id=5, recipe=recipe,
            verified_publication_media={PRIVATE: (MediaKind.IMAGE, 0)},
        )
