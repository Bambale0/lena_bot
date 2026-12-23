import pytest
from pydantic import ValidationError

from api.happywan_trend_recipe import TrendRecipe, assemble_authorized_recipe

FIXED = "published_asset_0123456789"
READER = "reader_media_ref_0123456789"
PRIVATE_PROMPT = "Transfer @Video 1 to @Image 1"
SRC = {
    "prompt": PRIVATE_PROMPT, "options": {"scenario": "reference", "duration": 3},
    "slots": [
        {"id": "person", "kind": "image", "title": "Своё фото"},
        {"id": "motion", "kind": "video", "title": "Движение", "fixed_publication_asset": FIXED},
    ],
}


def test_public_trend_has_no_private_recipe_or_asset_handles():
    recipe = TrendRecipe.model_validate(SRC)
    data = recipe.public()
    assert data["slots"] == [
        {"id": "person", "kind": "image", "title": "Своё фото", "replaceable": True, "required": True},
        {"id": "motion", "kind": "video", "title": "Движение", "replaceable": False, "required": True},
    ]
    assert PRIVATE_PROMPT not in str(data) and FIXED not in str(data)


@pytest.mark.parametrize("override", [
    {"prompt": "Bad token @Video 2"},
    {"options": {"scenario": "reference", "video_urls": ["https://private.example/ref.mp4"]}},
    {"slots": [SRC["slots"][0], SRC["slots"][0], SRC["slots"][1]]},
    {"slots": [SRC["slots"][0], {**SRC["slots"][1], "fixed_publication_asset": "https://outside.example/a"}]},
])
def test_bad_publication_fails_closed(override):
    with pytest.raises(ValidationError):
        TrendRecipe.model_validate({**SRC, **override})


@pytest.mark.asyncio
async def test_resolve_fixed_and_reader_with_independent_scopes():
    recipe = TrendRecipe.model_validate(SRC)

    async def resolve_public(kind, handle):
        assert (kind, handle) == ("video", FIXED)
        return "https://example.invalid/approved-video"

    async def resolve_reader(kind, handle):
        assert (kind, handle) == ("image", READER)
        return "https://example.invalid/owner-photo"

    values = await assemble_authorized_recipe(
        recipe, {"person": READER},
        resolve_publication_asset=resolve_public, resolve_reader_asset=resolve_reader,
    )
    assert values["video_urls"] == ["https://example.invalid/approved-video"]
    assert values["image_urls"] == ["https://example.invalid/owner-photo"]


@pytest.mark.asyncio
@pytest.mark.parametrize("assets", [
    {}, {"person": READER, "motion": READER}, {"person": "https://outside.example/own"},
])
async def test_reader_cannot_forge_or_override_fixed_asset(assets):
    async def never(*args):
        pytest.fail("No resolution is allowed for malformed slot requests")

    with pytest.raises(ValueError):
        await assemble_authorized_recipe(
            TrendRecipe.model_validate(SRC), assets,
            resolve_publication_asset=never, resolve_reader_asset=never,
        )

@pytest.mark.asyncio
async def test_optional_positions_must_not_renumber_prompt_references():
    optional_a = {"id": "extra_a", "kind": "image", "title": "Фото 2", "required": False}
    optional_b = {"id": "extra_b", "kind": "image", "title": "Фото 3", "required": False}
    raw = {**SRC, "slots": [*SRC["slots"], optional_a, optional_b]}
    with pytest.raises(ValidationError):
        TrendRecipe.model_validate({**raw, "prompt": "The missing slot @Image 2"})
    recipe = TrendRecipe.model_validate(raw)

    async def resolve_any(kind, handle):
        return f"https://example.invalid/{kind}/{handle}"

    async def resolve(assets):
        return await assemble_authorized_recipe(
            recipe, assets, resolve_publication_asset=resolve_any, resolve_reader_asset=resolve_any,
        )

    minimal = await resolve({"person": READER})
    assert len(minimal["image_urls"]) == 1
    extended = await resolve({"person": READER, "extra_a": "extra_owner_media_0123456789"})
    assert len(extended["image_urls"]) == 2
    with pytest.raises(ValueError):
        await resolve({"person": READER, "extra_b": "extra_owner_media_0123456789"})


def test_trend_accepts_native_maximum_without_truncating():
    prompt = "я" * 20_000
    recipe = TrendRecipe.model_validate({**SRC, "prompt": prompt})
    assert recipe.prompt == prompt
    with pytest.raises(ValidationError):
        TrendRecipe.model_validate({**SRC, "prompt": prompt + "я"})
