"""A public video repeat replays the creator's input recipe, not the rendered MP4."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api import seedance25_adapter
from api.miniapp_routes import _feed_card_out
from api.web.schemas import FeedCard
from bot.handlers import video_gen
from core import feed_remix_prompt
from db.models import GenerationType

pytest_plugins = ("tests.test_feed_remix_prompt_security",)

MODEL = seedance25_adapter.MODEL_KEY
USER = "https://example.test/visitor-photo.jpg"
AUTHOR_PHOTO = "https://example.test/author-photo.jpg"
RESULT_MP4 = "https://example.test/rendered-result.mp4"
AUTHOR_VIDEO = "https://example.test/original-input-video.mp4"
PROMPT = "A woman in a pearl jacket dances at dusk, with a cinematic camera move."


@pytest.mark.asyncio
async def test_telegram_genjutsu_repeat_keeps_existing_source_admission(video_launch, monkeypatch):
    from api.genjutsu_adapter import MOTION_MODEL

    video_launch.source.model = MOTION_MODEL
    video_launch.source.prompt = PROMPT
    video_launch.source.input_params = origin(video_url=AUTHOR_VIDEO)
    probe = AsyncMock(return_value=7)
    monkeypatch.setattr(video_gen, "resolve_genjutsu_source_duration", probe)
    # Genjutsu's installed feed-source admission is closed. Duration work must
    # not enable it merely because the standalone model accepts source videos.
    with pytest.raises(video_gen.FeedRemixUnavailable):
        await video_gen._prepare_feed_video_inputs(
            session=video_launch.kwargs["session"], db_user=video_launch.kwargs["db_user"], source_feed_gen_id=77,
            model_key=MOTION_MODEL, prompt=PROMPT, image_url=USER,
            data={"duration": 10, "resolution": "480p"},
        )
    probe.assert_not_awaited()
    video_launch.repo.spend_credits.assert_not_awaited()


def origin(*, video_url=None):
    return {
        "mode": "multimodal",
        "image_url": AUTHOR_PHOTO,
        "reference_video_url": video_url,
        "duration": 10,
        "resolution": "480p",
        "aspect_ratio": "9:16",
    }


def test_origin_video_refs_include_only_author_input_not_rendered_result():
    source = SimpleNamespace(
        gen_type=GenerationType.video, result_url=RESULT_MP4, input_params=origin(),
    )
    assert feed_remix_prompt.original_feed_video_references(source) == []
    source.input_params = origin(video_url=AUTHOR_VIDEO)
    assert feed_remix_prompt.original_feed_video_references(source) == [AUTHOR_VIDEO]


@pytest.mark.asyncio
async def test_api_feed_video_created_from_photo_reuses_author_prompt_without_any_video(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.prompt = PROMPT
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(
        model=MODEL,
        image_url=USER,
        mode="multimodal",
        # Old clients submit the rendered MP4 here. Server must ignore it.
        video_url=RESULT_MP4,
        duration=10,
        aspect_ratio="9:16",
        resolution="480p",
    )
    quote = await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    await api_launch.routes.remix_feed_post(77, body, api_launch.session, api_launch.user)
    submitted = api_launch.generate.await_args
    assert quote["cost_credits"] == 40
    assert submitted.args[1] == PROMPT
    assert submitted.kwargs["image_url"] == [USER]
    assert submitted.kwargs["reference_video_url"] is None
    saved = api_launch.save.await_args.kwargs["input_params"]
    assert saved["reference_video_url"] is None
    assert saved["duration"] == 10
    assert saved["aspect_ratio"] == "9:16"


@pytest.mark.asyncio
async def test_bot_replay_accepts_explicit_duration_ratio_and_resolution(video_launch):
    video_launch.source.gen_type = GenerationType.video
    video_launch.source.model = MODEL
    video_launch.source.prompt = PROMPT
    video_launch.source.result_url = RESULT_MP4
    video_launch.source.input_params = origin()
    _, _, restored, _ = await video_gen._prepare_feed_video_inputs(
        session=video_launch.kwargs["session"], db_user=video_launch.kwargs["db_user"],
        source_feed_gen_id=77, model_key=MODEL, prompt=PROMPT, image_url=USER,
        data={
            **video_launch.data,
            "duration_override": 15,
            "aspect_ratio_override": "16:9",
            "resolution_override": "720p",
        },
    )
    assert restored["duration"] == 15
    assert restored["resolution"] == "720p"
    assert restored["aspect_ratio"] == "16:9"


def test_exact_repeat_bot_keyboard_keeps_ratio_and_resolution_choices():
    repeat = {
        "feed_use_gen_id": 77,
        "feed_use_gen_type": "video",
        "feed_use_has_original_recipe": True,
        "feed_use_prompt": PROMPT,
        "model_key": MODEL,
        "mode": "multimodal",
        "duration": 10,
        "aspect_ratio": "9:16",
        "resolution": "480p",
    }
    callbacks = {
        str(button.callback_data)
        for row in video_gen._video_params_reply_markup(MODEL, repeat).inline_keyboard
        for button in row
    }
    assert "vpar_ratio:16:9" in callbacks
    assert "vpar_ratio:9:16" in callbacks
    assert "vpar_res:480p" in callbacks
    assert "vpar_res:720p" in callbacks


def test_source_edit_bot_keyboard_locks_time_but_wan_reference_does_not():
    edit = {"feed_use_gen_id": 77, "feed_use_gen_type": "video", "feed_use_needs_video_reference": True,
            "feed_use_prompt": "Edit the video: replace the clothing", "duration": 7}
    rows = video_gen._video_params_reply_markup(MODEL, edit).inline_keyboard
    assert not any(str(button.callback_data).startswith("vpar_dur:") for row in rows for button in row)
    assert "исходного" in video_gen._video_params_hint(MODEL, edit)
    rows = video_gen._video_params_reply_markup("wan/3-0-video", edit).inline_keyboard
    assert any(button.callback_data == "vpar_dur:15" for row in rows for button in row)


@pytest.mark.asyncio
async def test_api_source_only_photo_repeat_cannot_inject_new_video_reference(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(model=MODEL, image_url=USER, video_url=AUTHOR_VIDEO)
    for fn in (api_launch.routes.quote_feed_remix, api_launch.routes.remix_feed_post):
        with pytest.raises(HTTPException) as exc:
            await fn(77, body, api_launch.session, api_launch.user)
        assert exc.value.status_code == 422
    api_launch.charge.assert_not_awaited()
    api_launch.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_feed_video_created_from_photo_reuses_author_prompt_no_video(video_launch):
    video_launch.source.model = MODEL
    video_launch.source.prompt = PROMPT
    video_launch.source.result_url = RESULT_MP4
    video_launch.source.input_params = origin()
    data = {
        **video_launch.data,
        "reference_video_url": RESULT_MP4,
        "feed_use_source_video_url": RESULT_MP4,
        "mode": "multimodal",
    }
    prompt, images, fixed, source_id = await video_gen._prepare_feed_video_inputs(
        session=video_launch.kwargs["session"],
        db_user=video_launch.kwargs["db_user"],
        source_feed_gen_id=77,
        model_key=MODEL,
        prompt=PROMPT,
        image_url=USER,
        data=data,
    )
    assert prompt == PROMPT
    assert images == [USER]
    assert fixed["reference_video_url"] is None
    assert fixed["feed_use_source_video_url"] is None
    assert source_id == 77


@pytest.mark.asyncio
async def test_bot_feed_video_uses_real_author_video_when_it_was_submitted(video_launch):
    video_launch.source.model = MODEL
    video_launch.source.prompt = PROMPT
    video_launch.source.result_url = RESULT_MP4
    video_launch.source.input_params = origin(video_url=AUTHOR_VIDEO)
    prompt, images, fixed, _ = await video_gen._prepare_feed_video_inputs(
        session=video_launch.kwargs["session"],
        db_user=video_launch.kwargs["db_user"],
        source_feed_gen_id=77,
        model_key=MODEL,
        prompt=PROMPT,
        image_url=USER,
        data={**video_launch.data, "reference_video_url": RESULT_MP4},
    )
    assert prompt == PROMPT
    assert images == [USER]
    assert fixed["reference_video_url"] == AUTHOR_VIDEO


@pytest.mark.asyncio
async def test_api_source_video_repeat_accepts_explicit_ratio_and_resolution_overrides(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(
        model=MODEL, image_url=USER, mode="text", duration=5,
        aspect_ratio="adaptive", resolution="720p",
        aspect_ratio_override="16:9", resolution_override="720p",
    )
    quote = await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    await api_launch.routes.remix_feed_post(77, body, api_launch.session, api_launch.user)
    submitted = api_launch.generate.await_args
    assert quote["cost_credits"] == 40
    assert submitted.kwargs["duration"] == 10
    assert submitted.kwargs["aspect_ratio"] == "16:9"
    assert submitted.kwargs["resolution"] == "720p"
    assert submitted.kwargs["reference_video_url"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"aspect_ratio_override": "99:1"},
        {"resolution_override": "8K"},
    ],
)
async def test_api_source_video_repeat_rejects_unavailable_output_overrides(
    api_launch, overrides,
):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(
        model=MODEL,
        image_url=USER,
        **overrides,
    )

    with pytest.raises(HTTPException) as raised:
        await api_launch.routes.quote_feed_remix(
            77, body, api_launch.session, api_launch.user,
        )

    assert raised.value.status_code == 422
    api_launch.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_source_video_repeat_rejects_switch_to_other_model(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(model="veo3_fast", image_url=USER)
    with pytest.raises(HTTPException) as raised:
        await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    assert raised.value.status_code == 422
    api_launch.costs.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_feed_entry_does_not_stage_rendered_video_if_author_only_used_photo(monkeypatch):
    from bot.handlers import feed
    source = SimpleNamespace(
        id=77, model=MODEL, gen_type=GenerationType.video, prompt=PROMPT,
        input_params=origin(), result_url=RESULT_MP4,
    )
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr(feed.repo, "get_all_model_costs", AsyncMock(return_value=[]))
    call = SimpleNamespace(
        data="feed:use:77", message=SimpleNamespace(answer=AsyncMock()), answer=AsyncMock(),
    )
    state = AsyncMock()
    await feed.cb_feed_use(call, AsyncMock(), SimpleNamespace(id=42), state)
    params = state.update_data.await_args.kwargs
    assert params["feed_use_source_video_url"] is None
    assert params["feed_use_needs_video_reference"] is False


def test_feed_card_reports_only_public_recipe_capabilities_not_prompt():
    source = SimpleNamespace(
        id=77, user_id=99, model=MODEL, gen_type=GenerationType.video,
        prompt=PROMPT, result_url=RESULT_MP4, result_urls=None,
        likes_count=0, shares_count=0, created_at=datetime.now(timezone.utc),
        input_params=origin(), is_public_feed=True,
    )
    card = SimpleNamespace(generation=source, username="author", full_name=None,
                           aspect_ratio="9:16", remix_count=2, quality=None)
    mini = _feed_card_out(card, SimpleNamespace(id=42))
    web = FeedCard.from_feed_card(card).model_dump()
    for payload in (mini, web):
        assert payload["source_has_video_reference"] is False
        assert payload["original_duration"] == 10
        assert payload["original_aspect_ratio"] == "9:16"
        assert payload["original_resolution"] == "480p"
        assert "input_params" not in payload
        assert "reference_video_url" not in payload
    assert mini.get("prompt", "") == ""
    assert mini.get("prompt_visibility") == "hidden"
    source.input_params = origin(video_url=AUTHOR_VIDEO)
    assert _feed_card_out(card, None)["source_has_video_reference"] is True
    assert FeedCard.from_feed_card(card).source_has_video_reference is True


def test_derived_photo_card_exposes_nano21_prompt_only_capacity():
    source = SimpleNamespace(
        id=77, user_id=99, model="nano-banana-2", gen_type=GenerationType.image,
        prompt=PROMPT, result_url=AUTHOR_PHOTO, result_urls=None,
        likes_count=0, shares_count=0, created_at=datetime.now(timezone.utc),
        input_params={"reference_images": [AUTHOR_PHOTO]}, is_public_feed=True,
        source_feed_gen_id=55,
    )
    card = SimpleNamespace(generation=source, username="author", full_name=None,
                           aspect_ratio="9:16", remix_count=2, quality=None)
    mini = _feed_card_out(card, SimpleNamespace(id=42))
    web = FeedCard.from_feed_card(card).model_dump()
    for payload in (mini, web):
        assert payload["source_image_recipe_available"] is True
        assert payload["source_image_recipe_available_for_nano21"] is True
    assert PROMPT not in str(mini)


@pytest.mark.asyncio
async def test_api_photo_creator_replay_rejects_rendered_mp4_in_image_slots(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(model=MODEL, image_url=RESULT_MP4)
    with pytest.raises(HTTPException) as raised:
        await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    assert raised.value.status_code == 422
    api_launch.charge.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_exact_replay_rejects_unrelated_control_tokens(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(
        model=MODEL, image_url=USER, audio_ids=["__apix_seedance25:duration=30"],
    )
    with pytest.raises(HTTPException) as raised:
        await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    assert raised.value.status_code == 422
    api_launch.charge.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_public_replay_fails_explicitly_when_creator_used_private_audio(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = {**origin(), "audio_ids": ["seedance-audio:" + "a" * 48 + ".mp3"]}
    body = api_launch.routes.FeedRemixRequest(model=MODEL, image_url=USER)
    with pytest.raises(HTTPException, match="аудиодорожки автора") as raised:
        await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    assert raised.value.status_code == 422
    api_launch.charge.assert_not_awaited()


def test_source_provenance_is_unknown_if_no_input_snapshot():
    assert feed_remix_prompt.original_feed_video_references(
        SimpleNamespace(gen_type=GenerationType.video, result_url=RESULT_MP4, input_params=None)
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["kie", "neironych"])
@pytest.mark.parametrize("override", [None, 15, 30])
async def test_creator_photo_replay_provider_payload_has_no_video_input(api_launch, monkeypatch, provider, override):
    """Provider contract: neither Kie nor Neironych receives the rendered MP4."""
    from api import neironych_seedance_runtime, video_runtime_fixes

    api_launch.user.credits = 1000

    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.prompt = PROMPT
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    service = api_launch.routes.video_service

    async def select_provider(_model, *, kie, neironych):
        return await (kie() if provider == "kie" else neironych())

    monkeypatch.setattr(video_runtime_fixes, "submit_seedance", select_provider)
    monkeypatch.setattr(video_runtime_fixes, "ensure_video_reference_aspect_url", lambda url, **kwargs: url)
    monkeypatch.setattr(service, "_prepare_video_reference_urls", AsyncMock(side_effect=lambda urls: urls))
    monkeypatch.setattr(service, "_prepare_reference_video_url", AsyncMock(side_effect=lambda url: url))
    captured = {}

    async def neironych_submit(**kwargs):
        captured.update(kwargs)
        return "synthetic-replay-task"

    monkeypatch.setattr(neironych_seedance_runtime, "generate_product_video", neironych_submit)
    kie = AsyncMock(return_value={"code": 200, "data": {"taskId": "synthetic-replay-task"}})
    monkeypatch.setattr(service.kieai_client, "create_task", kie)

    async def dispatch(_model, prompt, **kwargs):
        return await video_runtime_fixes._seedance_generate(service, prompt, (), kwargs)

    api_launch.generate.side_effect = dispatch
    body = api_launch.routes.FeedRemixRequest(
        model=MODEL, image_url=USER, duration=5, resolution="720p", duration_override=override,
    )
    quote = await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    assert quote["cost_credits"] == (override or 10) * 4
    body.quoted_credits = quote["cost_credits"]
    await api_launch.routes.remix_feed_post(77, body, api_launch.session, api_launch.user)
    if provider == "kie":
        payload = kie.await_args.args[0]["input"]
        assert payload["reference_image_urls"] == [USER]
        assert not payload.get("reference_video_urls")
        assert payload["duration"] == (override or 10)
        assert payload["aspect_ratio"] == "9:16"
        assert payload["resolution"] == "480p"
        assert payload["prompt"] == PROMPT
    else:
        assert captured.get("reference_video_url") is None
        model_name, payload = neironych_seedance_runtime.build_product_payload(
            **{
                key: value for key, value in captured.items()
                if key not in {"idempotency_key", "submission_context"}
            },
            source_probe=None,
        )
        assert model_name
        assert payload.get("reference_videos") in (None, [])
        assert payload["reference_images"] == [{"url": USER}]
        assert payload["duration"] == (override or 10)
        assert payload["prompt"] == PROMPT
    assert RESULT_MP4 not in str(payload)


@pytest.mark.asyncio
async def test_text_only_creator_video_can_replay_prompt_without_photo(api_launch):
    model = "kling-2.6/text-to-video"
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = model
    api_launch.source.prompt = PROMPT
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = {**origin(), "image_url": None}
    body = api_launch.routes.FeedRemixRequest(model=model, mode="text")
    await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    await api_launch.routes.remix_feed_post(77, body, api_launch.session, api_launch.user)
    submitted = api_launch.generate.await_args
    assert submitted.args[1] == PROMPT
    assert submitted.kwargs["image_url"] is None
    assert submitted.kwargs["reference_video_url"] is None
    assert api_launch.save.await_args.kwargs["input_params"]["mode"] == "text"


@pytest.mark.asyncio
async def test_text_only_creator_video_rejects_viewer_photo(api_launch):
    model = "kling-2.6/text-to-video"
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = model
    api_launch.source.input_params = {**origin(), "image_url": None}
    body = api_launch.routes.FeedRemixRequest(model=model, image_url=USER)
    with pytest.raises(HTTPException) as raised:
        await api_launch.routes.quote_feed_remix(77, body, api_launch.session, api_launch.user)
    assert raised.value.status_code == 422
    api_launch.charge.assert_not_awaited()


@pytest.mark.asyncio
async def test_grok_replay_restores_creator_variant(api_launch):
    model = "grok-imagine/image-to-video"
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = model
    api_launch.source.input_params = {**origin(), "grok_mode": "fun"}
    body = api_launch.routes.FeedRemixRequest(model=model, image_url=USER, grok_mode="normal")
    await api_launch.routes.remix_feed_post(77, body, api_launch.session, api_launch.user)
    assert api_launch.generate.await_args.kwargs["grok_mode"] == "fun"


@pytest.mark.asyncio
async def test_telegram_exact_replay_rejects_extra_viewer_audio(video_launch):
    video_launch.source.model = MODEL
    video_launch.source.input_params = origin()
    with pytest.raises(video_gen.FeedRemixUnavailable):
        await video_gen._prepare_feed_video_inputs(
            session=video_launch.kwargs["session"],
            db_user=video_launch.kwargs["db_user"],
            source_feed_gen_id=77,
            model_key=MODEL,
            prompt=video_launch.source.prompt,
            image_url=USER,
            data={**video_launch.data, "audio_ids": ["user-added-audio-id"]},
        )


@pytest.mark.asyncio
async def test_telegram_text_only_feed_prepares_without_new_ref(video_launch):
    model = "kling-2.6/text-to-video"
    video_launch.source.model = model
    video_launch.source.input_params = {**origin(), "image_url": None}
    prompt, images, data, parent = await video_gen._prepare_feed_video_inputs(
        session=video_launch.kwargs["session"],
        db_user=video_launch.kwargs["db_user"],
        source_feed_gen_id=77, model_key=model,
        prompt=video_launch.source.prompt,
        image_url=None, data=video_launch.data,
    )
    assert prompt == video_launch.source.prompt
    assert images == []
    assert data["mode"] == "text"
    assert data["reference_video_url"] is None
    assert parent == 77


def test_old_legacy_surface_uses_same_safe_feed_recipe_runner():
    from pathlib import Path
    source = (Path(__file__).parent.parent / "webapp/src/main.jsx").read_text()
    assert 'import { openFeedRemixRunner } from "./features/feed-remix-runner"' in source
    assert 'typeof feedItem.source_has_video_reference === "boolean"' in source
    assert 'openFeedRemixRunner(feedItem)' in source



@pytest.mark.asyncio
async def test_seedance_feed_remix_missing_image_two_rejects_quote_and_launch_before_charge(api_launch):
    api_launch.source.gen_type = GenerationType.video
    api_launch.source.model = MODEL
    api_launch.source.prompt = "Use @Image1 as the person, outfit in @Image2."
    api_launch.source.result_url = RESULT_MP4
    api_launch.source.input_params = origin()
    body = api_launch.routes.FeedRemixRequest(
        model=MODEL, image_url=USER, duration=10,
        aspect_ratio="9:16", resolution="480p",
    )
    for route in (api_launch.routes.quote_feed_remix, api_launch.routes.remix_feed_post):
        with pytest.raises(HTTPException) as error:
            await route(77, body, api_launch.session, api_launch.user)
        assert error.value.status_code == 422
        assert "2" in str(error.value.detail)
        assert "1" in str(error.value.detail)
        assert "добав" in str(error.value.detail).lower()
    api_launch.charge.assert_not_awaited()
    api_launch.generate.assert_not_awaited()


def test_seedance_feed_public_cards_expose_required_image_two_without_author_prompt():
    source = SimpleNamespace(
        id=77, user_id=99, model=MODEL, gen_type=GenerationType.video,
        prompt="Keep face in @Image1; copy outfit from @Image2; private text",
        result_url=RESULT_MP4, result_urls=None,
        likes_count=0, shares_count=0, created_at=datetime.now(timezone.utc),
        input_params=origin(), is_public_feed=True,
    )
    card = SimpleNamespace(generation=source, username="author", full_name=None,
                           aspect_ratio="9:16", remix_count=0, quality=None)
    for payload in (_feed_card_out(card, SimpleNamespace(id=42)), FeedCard.from_feed_card(card).model_dump()):
        assert payload["source_required_photo_count"] == 2
        assert "private text" not in str({k: v for k, v in payload.items() if k != "prompt"})


@pytest.mark.asyncio
async def test_seedance_telegram_feed_entry_asks_for_both_reader_photos(monkeypatch):
    from bot.handlers import feed

    source = SimpleNamespace(
        id=77, model=MODEL, gen_type=GenerationType.video,
        prompt="A person in @Image1 wears @Image2.",
        input_params=origin(), result_url=RESULT_MP4,
    )
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr(feed.repo, "get_all_model_costs", AsyncMock(return_value=[]))
    call = SimpleNamespace(data="feed:use:77", message=SimpleNamespace(answer=AsyncMock()), answer=AsyncMock())
    state = AsyncMock()
    await feed.cb_feed_use(call, AsyncMock(), SimpleNamespace(id=42), state)
    assert state.update_data.await_args.kwargs["feed_use_required_photos"] == 2
    assert "Для повтора нужно фото: 2" in call.message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_seedance_telegram_video_preflight_asks_for_second_photo(video_launch):
    video_launch.source.model = MODEL
    video_launch.source.prompt = "Use the face from @Image1 and clothing from @Image2."
    video_launch.source.input_params = origin()
    with pytest.raises(video_gen.FeedRemixUnavailable, match="2"):
        await video_gen._prepare_feed_video_inputs(
            session=video_launch.kwargs["session"], db_user=video_launch.kwargs["db_user"],
            source_feed_gen_id=77, model_key=MODEL,
            prompt=video_launch.source.prompt, image_url=USER, data=video_launch.data,
        )
    video_launch.repo.spend_credits.assert_not_awaited()


@pytest.mark.parametrize("mode,count", [("edit", 4), ("reference", 3), ("first", 1), ("first_last", 2)])
def test_wan_feed_public_cards_expose_required_photo_count_without_references(mode, count):
    source = SimpleNamespace(
        id=77, user_id=99, model="wan/3-0-video", gen_type=GenerationType.video,
        prompt=PROMPT, result_url=RESULT_MP4, result_urls=None,
        likes_count=0, shares_count=0, created_at=datetime.now(timezone.utc),
        input_params={"wan30_request": {"model": "wan/3-0-video", "mode": mode,
            "reference_image_urls": [f"https://example.test/private-{i}.png" for i in range(count)],
            "reference_video_urls": [AUTHOR_VIDEO] if mode == "edit" else []}},
        is_public_feed=True,
    )
    card = SimpleNamespace(generation=source, username="author", full_name=None,
                           aspect_ratio="9:16", remix_count=0, quality=None)
    for payload in (_feed_card_out(card, SimpleNamespace(id=42)), FeedCard.from_feed_card(card).model_dump()):
        assert payload["source_required_photo_count"] == count
        assert "private-" not in str(payload)


@pytest.mark.asyncio
async def test_wan_feed_entry_announces_recipe_photo_count(monkeypatch):
    from bot.handlers import feed
    source = SimpleNamespace(
        id=77, model="wan/3-0-video", gen_type=GenerationType.video, prompt=PROMPT,
        input_params={"wan30_request": {"model": "wan/3-0-video", "mode": "edit",
            "reference_image_urls": [f"https://example.test/private-{i}.png" for i in range(4)],
            "reference_video_urls": [AUTHOR_VIDEO]}}, result_url=RESULT_MP4,
    )
    monkeypatch.setattr(feed.repo, "get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr(feed.repo, "get_all_model_costs", AsyncMock(return_value=[]))
    call = SimpleNamespace(data="feed:use:77", message=SimpleNamespace(answer=AsyncMock()), answer=AsyncMock())
    state = AsyncMock()
    await feed.cb_feed_use(call, AsyncMock(), SimpleNamespace(id=42), state)
    assert state.update_data.await_args.kwargs["feed_use_required_photos"] == 4
    assert "Для повтора нужно фото: 4" in call.message.answer.await_args.args[0]
