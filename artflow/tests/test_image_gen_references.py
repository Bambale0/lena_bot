from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.image_errors import image_generation_user_error, telegram_image_error_text
from bot.handlers import image_gen
from db.models import GenerationType


def test_banana_safety_error_is_user_friendly() -> None:
    error = (
        "CometAPI Gemini image fallback returned no image URLs for nano-banana-pro: "
        "{'candidates': [{'finishReason': 'IMAGE_SAFETY'}]}"
    )

    assert "safety/moderation" in image_generation_user_error(error)
    assert "💋 возвращены" in telegram_image_error_text(error)


def test_banana_no_image_error_is_user_friendly() -> None:
    error = (
        "CometAPI Gemini image fallback returned no image URLs for nano-banana-2: "
        "{'candidates': [{'finishReason': 'NO_IMAGE'}]}"
    )

    assert "не смогла собрать изображение" in image_generation_user_error(error)


@pytest.mark.asyncio
async def test_ensure_active_image_session_passes_multi_ref_ids(monkeypatch) -> None:
    monkeypatch.setattr(image_gen, "_telegram_file_url", AsyncMock(side_effect=lambda _bot, fid: f"https://example.test/{fid}.jpg"))
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "model_key": "nano-banana-pro",
        "mode": "image",
        "aspect_ratio": "1:1",
        "quality": "2K",
        "count": 1,
        "image_file_id": "ref_1",
        "ref_file_ids": ["ref_1", "ref_2"],
    })
    db_user = SimpleNamespace(id=42)

    create_image_session = AsyncMock(return_value=SimpleNamespace(id=7))
    repo_stub = SimpleNamespace(
        get_active_image_session=AsyncMock(return_value=None),
        create_image_session=create_image_session,
    )
    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen._ensure_active_image_session_from_state(
            session=AsyncMock(),
            state=state,
            db_user=db_user,
        )

    assert create_image_session.await_args.kwargs["reference_file_ids"] == ["ref_1", "ref_2"]


@pytest.mark.asyncio
async def test_ensure_active_image_session_persists_carried_reference_url() -> None:
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "model_key": "wan/2-7-image",
        "mode": "image",
        "image_mode": "image",
        "aspect_ratio": None,
        "quality": "2K",
        "count": 1,
        "remix_reference_url": "https://example.test/remix-base.jpg",
    })
    db_user = SimpleNamespace(id=42)

    create_image_session = AsyncMock(return_value=SimpleNamespace(id=7))
    repo_stub = SimpleNamespace(
        get_active_image_session=AsyncMock(return_value=None),
        create_image_session=create_image_session,
    )
    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen._ensure_active_image_session_from_state(
            session=AsyncMock(),
            state=state,
            db_user=db_user,
        )

    assert create_image_session.await_args.kwargs["mode"] == "image"
    assert create_image_session.await_args.kwargs["reference_url"] == "https://example.test/remix-base.jpg"


@pytest.mark.asyncio
async def test_ensure_active_image_session_replaces_stale_active_session_and_resets_bad_count() -> None:
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "model_key": "nano-banana-2",
        "mode": "text",
        "aspect_ratio": "16:9",
        "quality": "2K",
        "count": 3,
    })
    db_user = SimpleNamespace(id=42)
    existing = SimpleNamespace(id=11, model="seedream/4.5-text-to-image")

    create_image_session = AsyncMock(return_value=SimpleNamespace(id=12))
    repo_stub = SimpleNamespace(
        get_active_image_session=AsyncMock(return_value=existing),
        create_image_session=create_image_session,
    )
    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen._ensure_active_image_session_from_state(
            session=AsyncMock(),
            state=state,
            db_user=db_user,
        )

    assert create_image_session.await_args.kwargs["model"] == "nano-banana-2"
    assert create_image_session.await_args.kwargs["count"] == 1
    state.update_data.assert_awaited_with(image_session_id=12, count=1, image_count=1)


@pytest.mark.asyncio
async def test_dynamic_continue_keeps_carried_reference_without_upload_prompt() -> None:
    call = SimpleNamespace(data="img_dyn:continue:wan/2-7-image", message=SimpleNamespace())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "model_key": "wan/2-7-image",
        "mode": "image",
        "image_mode": "image",
        "remix_reference_url": "https://example.test/remix-base.jpg",
    })

    with (
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()) as edit_message,
        patch("bot.handlers.image_gen.safe_answer_callback", AsyncMock()),
    ):
        await image_gen.cb_image_dynamic_continue(call, state)

    state.set_state.assert_awaited_once_with(image_gen.ImageGenFSM.prompt_input)
    assert "Референс уже сохранён" in edit_message.await_args.args[1]
    assert state.update_data.await_args.kwargs["mode"] == "image"


@pytest.mark.asyncio
async def test_prompt_reference_photo_with_caption_launches_prompt_handler(monkeypatch) -> None:
    monkeypatch.setattr(image_gen, "_telegram_file_url", AsyncMock(side_effect=lambda _bot, fid: f"https://example.test/{fid}.jpg"))
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_id="ref_1", file_size=100)],
        caption="сделай студийный свет",
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "model_key": "seedream/5-pro-text-to-image",
        "ref_file_ids": [],
    })

    with patch("bot.handlers.image_gen.handle_prompt", AsyncMock()) as handle_prompt:
        await image_gen.handle_prompt_reference_upload(
            message,
            state,
            AsyncMock(),
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    state.update_data.assert_awaited_with(
        image_session_id=None,
        image_file_id="ref_1",
        ref_file_ids=["ref_1"],
        mode="image",
        image_mode="image",
    )
    handle_prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_prompt_input_shows_review_before_launching_generation() -> None:
    message = SimpleNamespace(text="нарисуй красный рюкзак", caption=None, answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"mode": "text", "image_mode": "text"})
    image_session = SimpleNamespace(
        id=7,
        model="seedream/5-pro-text-to-image",
        mode="text",
        aspect_ratio="1:1",
        quality="basic",
        count=1,
    )

    with (
        patch("bot.handlers.image_gen._ensure_active_image_session_from_state", AsyncMock(return_value=image_session)),
        patch("bot.handlers.image_gen._session_reference_url", AsyncMock(return_value=None)),
        patch("bot.handlers.image_gen._promote_reference_mode_if_needed", AsyncMock(return_value="text")),
        patch(
            "bot.handlers.image_gen.repo.resolve_image_model_cost",
            AsyncMock(return_value=SimpleNamespace(credits=2)),
        ),
        patch("bot.handlers.image_gen._launch_session_generation", AsyncMock()) as launch,
    ):
        await image_gen.handle_prompt(
            message,
            state,
            AsyncMock(),
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    launch.assert_not_awaited()
    state.set_state.assert_awaited_with(image_gen.ImageGenFSM.review)
    assert "Проверь задачу" in message.answer.await_args.args[0]
    markup = message.answer.await_args.kwargs["reply_markup"]
    callbacks = {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    }
    assert "img_review:ratio" in callbacks
    assert "img_review:quality" in callbacks
    assert "img_review:launch" in callbacks


@pytest.mark.asyncio
async def test_first_generation_ratio_can_change_from_review() -> None:
    call = SimpleNamespace(
        data="img_review:ratio:set:9:16",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    image_session = SimpleNamespace(
        id=7,
        model="seedream/5-pro-text-to-image",
        mode="text",
        aspect_ratio="1:1",
        quality="basic",
        count=1,
    )
    session = AsyncMock()

    with (
        patch(
            "bot.handlers.image_gen._ensure_active_image_session_from_state",
            AsyncMock(return_value=image_session),
        ),
        patch("bot.handlers.image_gen._show_image_review", AsyncMock()) as show_review,
    ):
        await image_gen.cb_image_review_ratio_set(
            call,
            state,
            session,
            SimpleNamespace(id=42),
        )

    assert image_session.aspect_ratio == "9:16"
    session.commit.assert_awaited_once()
    show_review.assert_awaited_once()


@pytest.mark.asyncio
async def test_model_selection_opens_task_first_composer_for_any_model() -> None:
    call = SimpleNamespace(
        data="img_model:gpt-image-2-text-to-image",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_state = AsyncMock(return_value=None)
    state.get_data = AsyncMock(return_value={})

    with (
        patch(
            "bot.handlers.image_wizard_v2.repo.resolve_image_model_cost",
            AsyncMock(return_value=SimpleNamespace(credits=2)),
        ),
        patch("bot.handlers.image_wizard_v2.safe_edit_message", AsyncMock()) as edit_message,
        patch("bot.handlers.image_wizard_v2.safe_answer_callback", AsyncMock()),
    ):
        await image_gen.cb_image_model(call, state, AsyncMock(), SimpleNamespace(id=7))

    state.set_state.assert_awaited_with(image_gen.ImageGenFSM.prompt_input)
    text = edit_message.await_args.args[1]
    callbacks = [
        button.callback_data
        for row in edit_message.await_args.kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "GPT Image 2" in text
    assert "Можно сразу отправлять" in text
    assert "Выбери параметры" not in text
    assert "img_v2:ratio" in callbacks
    assert "img_v2:quality" in callbacks
    assert "img_v2:refs" in callbacks


@pytest.mark.asyncio
async def test_session_reference_url_uses_stored_reference_file_ids() -> None:
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        reference_file_ids='["ref_1", "ref_2"]',
        reference_file_id="ref_1",
        reference_url=None,
        last_result_url=None,
    )

    with patch("bot.handlers.image_gen._telegram_file_url", AsyncMock(side_effect=[
        "https://example.test/ref_1.jpg",
        "https://example.test/ref_2.jpg",
    ])):
        result = await image_gen._session_reference_url(
            AsyncMock(),
            image_session,
            prefer_last_result=False,
            state=None,
        )

    assert result == [
        "https://example.test/ref_1.jpg",
        "https://example.test/ref_2.jpg",
    ]


@pytest.mark.asyncio
async def test_session_reference_url_ignores_state_refs_from_other_session() -> None:
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        reference_file_ids='["stored_ref"]',
        reference_file_id="stored_ref",
        reference_url=None,
        last_result_url=None,
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "image_session_id": 99,
        "ref_file_ids": ["stale_ref"],
    })

    with patch("bot.handlers.image_gen._telegram_file_url", AsyncMock(return_value="https://example.test/stored.jpg")) as file_url:
        result = await image_gen._session_reference_url(
            AsyncMock(),
            image_session,
            prefer_last_result=False,
            state=state,
        )

    assert result == "https://example.test/stored.jpg"
    file_url.assert_awaited_once()
    assert file_url.await_args.args[1] == "stored_ref"


@pytest.mark.asyncio
async def test_session_reference_url_prefers_last_result_for_remix() -> None:
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        reference_file_ids='["ref_1"]',
        reference_file_id="ref_1",
        reference_url="https://example.test/original.jpg",
        last_result_url="https://example.test/remix-base.jpg",
    )

    result = await image_gen._session_reference_url(
        AsyncMock(),
        image_session,
        prefer_last_result=True,
        state=None,
    )

    assert result == "https://example.test/remix-base.jpg"


@pytest.mark.asyncio
async def test_session_reference_url_falls_back_to_saved_reference_when_no_last_result() -> None:
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        reference_file_ids='["ref_1"]',
        reference_file_id="ref_1",
        reference_url=None,
        last_result_url=None,
    )

    with patch("bot.handlers.image_gen._telegram_file_url", AsyncMock(return_value="https://example.test/ref_1.jpg")):
        result = await image_gen._session_reference_url(
            AsyncMock(),
            image_session,
            prefer_last_result=True,
            state=None,
        )

    assert result == "https://example.test/ref_1.jpg"


def test_requires_reference_image_only_for_image_only_models() -> None:
    assert image_gen._requires_reference_image("wan/2-7-image-pro") is False
    assert image_gen._requires_reference_image("nano-banana-pro") is False
    assert image_gen._requires_reference_image("qwen/image-edit") is True


def test_style_edit_prompt_scopes_hair_color_to_hair_only() -> None:
    prompt = image_gen._style_edit_prompt("hair_color", "пастельно розовый")

    assert "пастельно розовый" in prompt
    assert "Change ONLY the main person's hair color" in prompt
    assert "cars" in prompt
    assert "Do not recolor anything except the hair" in prompt


@pytest.mark.asyncio
async def test_handle_session_prompt_wraps_hair_color_style_edit() -> None:
    message = SimpleNamespace(text="пастельно розовый", answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "remix_mode": True,
        "style_edit_kind": "hair_color",
        "remix_reference_url": "https://example.test/base.jpg",
        "remix_parent_generation_id": 99,
        "mode": "image",
        "image_mode": "image",
    })
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="image",
        last_generation_id=99,
    )
    launch = AsyncMock(return_value=True)

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 99))),
        patch("bot.handlers.image_gen._launch_session_generation", launch),
    ):
        await image_gen.handle_session_prompt(
            message,
            state,
            AsyncMock(),
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    sent_prompt = launch.await_args.kwargs["prompt"]
    assert "пастельно розовый" in sent_prompt
    assert "Do not recolor anything except the hair" in sent_prompt
    assert any(call.kwargs == {"style_edit_kind": None} for call in state.update_data.await_args_list)


@pytest.mark.asyncio
async def test_handle_session_prompt_does_not_reuse_stale_feed_source_for_new_prompt() -> None:
    message = SimpleNamespace(text="my own prompt", answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "source_feed_gen_id": 77,
        "mode": "text",
        "image_mode": "text",
        "remix_mode": False,
    })
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="text",
        last_generation_id=99,
    )
    launch = AsyncMock(return_value=True)

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen._launch_session_generation", launch),
    ):
        await image_gen.handle_session_prompt(
            message,
            state,
            AsyncMock(),
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    assert launch.await_args.kwargs["source_feed_gen_id"] is None


@pytest.mark.asyncio
async def test_handle_session_prompt_does_not_reuse_stale_feed_source_for_own_remix() -> None:
    message = SimpleNamespace(text="make it brighter", answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "source_feed_gen_id": 77,
        "mode": "image",
        "image_mode": "image",
        "remix_mode": True,
        "remix_parent_generation_id": 99,
        "remix_reference_url": "https://example.test/own.jpg",
    })
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="image",
        last_generation_id=99,
    )
    parent_gen = SimpleNamespace(id=99, user_id=42, source_feed_gen_id=None)
    launch = AsyncMock(return_value=True)
    repo_stub = SimpleNamespace(get_generation_by_id=AsyncMock(return_value=parent_gen))

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 99))),
        patch("bot.handlers.image_gen._launch_session_generation", launch),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.handle_session_prompt(
            message,
            state,
            AsyncMock(),
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    assert launch.await_args.kwargs["source_feed_gen_id"] is None


@pytest.mark.asyncio
async def test_session_remix_keeps_user_reference_ids_for_later_variants() -> None:
    call = SimpleNamespace(
        data="img_session:remix:99",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"image_session_id": 7})
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="image",
        reference_file_id="face_ref_1",
        reference_file_ids='["face_ref_1", "face_ref_2"]',
        reference_url=None,
        last_result_url="https://example.test/previous.jpg",
        last_generation_id=99,
    )
    parent_gen = SimpleNamespace(
        id=99,
        user_id=42,
        result_url="https://example.test/current-result.jpg",
        source_feed_gen_id=None,
    )
    session_obj = AsyncMock()
    repo_stub = SimpleNamespace(get_generation_by_id=AsyncMock(return_value=parent_gen))

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 99))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()),
    ):
        await image_gen.cb_image_session_remix(
            call,
            session_obj,
            state,
            SimpleNamespace(id=42),
        )

    assert image_session.reference_file_id == "face_ref_1"
    assert image_session.reference_file_ids == '["face_ref_1", "face_ref_2"]'
    assert image_session.reference_url is None
    session_obj.commit.assert_not_awaited()
    state.update_data.assert_awaited()
    updates = state.update_data.await_args.kwargs
    assert updates["remix_reference_url"] == "https://example.test/current-result.jpg"
    assert updates["ref_file_ids"] == []


@pytest.mark.asyncio
async def test_style_edit_keeps_user_reference_ids_for_later_variants() -> None:
    call = SimpleNamespace(
        data="img_style:hair_color:99",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"image_session_id": 7})
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="image",
        reference_file_id="face_ref_1",
        reference_file_ids='["face_ref_1", "face_ref_2"]',
        reference_url=None,
        last_result_url="https://example.test/previous.jpg",
        last_generation_id=99,
    )
    parent_gen = SimpleNamespace(
        id=99,
        user_id=42,
        result_url="https://example.test/current-result.jpg",
        source_feed_gen_id=None,
    )
    session_obj = AsyncMock()
    repo_stub = SimpleNamespace(get_generation_by_id=AsyncMock(return_value=parent_gen))

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 99))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()),
    ):
        await image_gen.cb_image_style_choice(
            call,
            session_obj,
            state,
            SimpleNamespace(id=42),
        )

    assert image_session.reference_file_id == "face_ref_1"
    assert image_session.reference_file_ids == '["face_ref_1", "face_ref_2"]'
    assert image_session.reference_url is None
    session_obj.commit.assert_not_awaited()
    state.update_data.assert_awaited()
    updates = state.update_data.await_args.kwargs
    assert updates["remix_reference_url"] == "https://example.test/current-result.jpg"
    assert updates["style_edit_kind"] == "hair_color"
    assert updates["ref_file_ids"] == []


@pytest.mark.asyncio
async def test_repeat_variant_uses_saved_user_references_not_last_result() -> None:
    call = SimpleNamespace(
        data="img_session:repeat:101",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"image_session_id": 7})
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="image",
        reference_file_id="face_ref_1",
        reference_file_ids='["face_ref_1", "face_ref_2"]',
        reference_url=None,
        last_result_url="https://example.test/generated-wrong-face.jpg",
        last_generation_id=101,
        count=1,
        aspect_ratio="9:16",
        quality="2K",
    )
    last_gen = SimpleNamespace(
        id=101,
        prompt="same prompt",
        source_feed_gen_id=None,
    )
    repo_stub = SimpleNamespace(get_last_session_generation=AsyncMock(return_value=last_gen))
    launch = AsyncMock(return_value=True)

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 101))),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()) as edit_message,
        patch("bot.handlers.image_gen._launch_session_generation", launch),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.cb_image_session_repeat(
            call,
            AsyncMock(),
            state,
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    launch.assert_not_awaited()
    text = edit_message.await_args.args[1]
    assert "Повтор генерации" in text
    assert "Референсы: <b>2/" in text
    assert "Формат: <b>9:16</b>" in text
    assert "same prompt" in text
    state.update_data.assert_awaited()
    assert state.update_data.await_args.kwargs["pending_action_type"] == image_gen.ImageGenerationAction.repeat.value


@pytest.mark.asyncio
async def test_repeat_launch_uses_saved_user_references_not_last_result() -> None:
    call = SimpleNamespace(
        data="img_repeat:launch",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "image_session_id": 7,
        "pending_image_prompt": "same prompt",
        "pending_parent_generation_id": 101,
    })
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="image",
        reference_file_id="face_ref_1",
        reference_file_ids='["face_ref_1", "face_ref_2"]',
        reference_url=None,
        last_result_url="https://example.test/generated-wrong-face.jpg",
        last_generation_id=101,
        count=1,
        aspect_ratio="9:16",
        quality="2K",
    )
    launch = AsyncMock(return_value=True)

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen._telegram_file_url", AsyncMock(side_effect=[
            "https://example.test/face-1.jpg",
            "https://example.test/face-2.jpg",
        ])),
        patch("bot.handlers.image_gen._launch_session_generation", launch),
        patch("bot.handlers.image_gen.safe_answer_callback", AsyncMock()),
    ):
        await image_gen.cb_image_repeat_launch(
            call,
            AsyncMock(),
            state,
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    assert launch.await_args.kwargs["prompt"] == "same prompt"
    assert launch.await_args.kwargs["reference_url"] == [
        "https://example.test/face-1.jpg",
        "https://example.test/face-2.jpg",
    ]
    assert launch.await_args.kwargs["reference_url"] != "https://example.test/generated-wrong-face.jpg"


@pytest.mark.asyncio
async def test_repeat_model_change_keeps_repeat_flow_and_updates_session() -> None:
    call = SimpleNamespace(
        data="img_model:seedream/5-pro-text-to-image",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_state = AsyncMock(return_value=image_gen.ImageGenFSM.model_select.state)
    state.get_data = AsyncMock(return_value={
        "repeat_model_select": True,
        "pending_image_prompt": "same prompt",
        "pending_action_type": image_gen.ImageGenerationAction.repeat.value,
        "image_session_id": 7,
    })
    image_session = SimpleNamespace(
        id=7,
        model="seedream/4.5-text-to-image",
        mode="text",
        aspect_ratio="1:1",
        quality="basic",
        count=1,
        reference_file_id=None,
        reference_file_ids=None,
        reference_url=None,
        last_result_url=None,
        last_prompt="old prompt",
    )
    fake_session = AsyncMock()

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen._sync_state_with_image_session", AsyncMock()),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()) as edit_message,
        patch("bot.handlers.image_gen.safe_answer_callback", AsyncMock()) as answer_callback,
    ):
        await image_gen.cb_image_model(
            call,
            state,
            fake_session,
            SimpleNamespace(id=42),
        )

    assert image_session.model == "seedream/5-pro-text-to-image"
    fake_session.commit.assert_awaited_once()
    assert any(
        kwargs.get("repeat_model_select") is False and kwargs.get("pending_action_type") == image_gen.ImageGenerationAction.repeat.value
        for _, kwargs in state.update_data.await_args_list
    )
    assert "Повтор генерации" in edit_message.await_args.args[1]
    assert "Seedream 5" in edit_message.await_args.args[1]
    assert edit_message.await_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data == "img_repeat:model:7"
    answer_callback.assert_awaited()


def test_repeat_defaults_to_portrait_when_model_supports_it() -> None:
    image_session = SimpleNamespace(
        model="seedream/5-pro-text-to-image",
        mode="image",
        aspect_ratio="1:1",
        quality="basic",
    )

    changed = image_gen._apply_default_repeat_ratio(image_session, {})

    assert changed is True
    assert image_session.aspect_ratio == "9:16"


def test_repeat_keeps_explicitly_selected_ratio() -> None:
    image_session = SimpleNamespace(
        model="seedream/5-pro-text-to-image",
        mode="image",
        aspect_ratio="1:1",
        quality="basic",
    )

    changed = image_gen._apply_default_repeat_ratio(
        image_session,
        {
            "pending_action_type": image_gen.ImageGenerationAction.repeat.value,
            "repeat_aspect_ratio_explicit": True,
        },
    )

    assert changed is False
    assert image_session.aspect_ratio == "1:1"


@pytest.mark.asyncio
async def test_handle_session_photo_switches_active_session_to_image_mode(monkeypatch) -> None:
    monkeypatch.setattr(image_gen, "_telegram_file_url", AsyncMock(side_effect=lambda _bot, fid: f"https://example.test/{fid}.jpg"))
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_size=10, file_id="ref_1")],
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={})
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-2",
        mode="text",
        last_generation_id=99,
    )
    session_obj = AsyncMock()
    repo_stub = SimpleNamespace(
        update_image_session_references=AsyncMock(),
        get_generation_by_id=AsyncMock(
            return_value=SimpleNamespace(id=99, user_id=42, source_feed_gen_id=None),
        ),
    )

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.handle_session_photo(
            message,
            state,
            session_obj,
            SimpleNamespace(id=42),
        )

    repo_stub.update_image_session_references.assert_awaited_once_with(
        session_obj,
        7,
        ["ref_1"],
        mode="image",
    )
    assert image_session.mode == "image"
    state.update_data.assert_awaited_once_with(
        image_file_id="ref_1",
        ref_file_ids=["ref_1"],
        reference_urls=[],
        reference_url=None,
        carryover_reference_urls=[],
        carryover_reference_url=None,
        remix_reference_url=None,
        image_session_id=7,
        mode="image",
        image_mode="image",
    )


@pytest.mark.asyncio
async def test_handle_session_photo_uses_last_generation_source_not_stale_state(monkeypatch) -> None:
    monkeypatch.setattr(image_gen, "_telegram_file_url", AsyncMock(side_effect=lambda _bot, fid: f"https://example.test/{fid}.jpg"))
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_size=10, file_id="ref_1")],
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"source_feed_gen_id": 77})
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="image",
        reference_file_id=None,
        reference_file_ids=None,
        reference_url=None,
        last_generation_id=99,
    )
    parent_gen = SimpleNamespace(id=99, user_id=42, source_feed_gen_id=None)
    session_obj = AsyncMock()
    repo_stub = SimpleNamespace(
        update_image_session_references=AsyncMock(),
        get_generation_by_id=AsyncMock(return_value=parent_gen),
    )

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.handle_session_photo(
            message,
            state,
            session_obj,
            SimpleNamespace(id=42),
        )

    markup = message.answer.await_args.kwargs["reply_markup"]
    texts = {button.text for row in markup.inline_keyboard for button in row}
    assert "📤 В ленту" in texts
    assert "📚 В библиотеку" in texts
    assert any(call.kwargs == {"source_feed_gen_id": None} for call in state.update_data.await_args_list)


@pytest.mark.asyncio
async def test_handle_session_photo_appends_reference_for_multiref_model(monkeypatch) -> None:
    monkeypatch.setattr(image_gen, "_telegram_file_url", AsyncMock(side_effect=lambda _bot, fid: f"https://example.test/{fid}.jpg"))
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_size=10, file_id="outfit_ref")],
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "image_session_id": 7,
        "ref_file_ids": ["face_ref"],
    })
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="image",
        reference_file_id="face_ref",
        reference_file_ids='["face_ref"]',
        reference_url=None,
        last_generation_id=99,
    )
    session_obj = AsyncMock()
    repo_stub = SimpleNamespace(
        update_image_session_references=AsyncMock(),
        get_generation_by_id=AsyncMock(
            return_value=SimpleNamespace(id=99, user_id=42, source_feed_gen_id=None),
        ),
    )

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.handle_session_photo(
            message,
            state,
            session_obj,
            SimpleNamespace(id=42),
        )

    repo_stub.update_image_session_references.assert_awaited_once_with(
        session_obj,
        7,
        ["face_ref", "outfit_ref"],
        mode="image",
    )
    state.update_data.assert_awaited_once_with(
        image_file_id="face_ref",
        ref_file_ids=["face_ref", "outfit_ref"],
        reference_urls=[],
        reference_url=None,
        carryover_reference_urls=[],
        carryover_reference_url=None,
        remix_reference_url=None,
        image_session_id=7,
        mode="image",
        image_mode="image",
    )


@pytest.mark.asyncio
async def test_handle_session_photo_keeps_single_reference_for_single_ref_model(monkeypatch) -> None:
    monkeypatch.setattr(image_gen, "_telegram_file_url", AsyncMock(side_effect=lambda _bot, fid: f"https://example.test/{fid}.jpg"))
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_size=10, file_id="new_ref")],
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "image_session_id": 7,
        "ref_file_ids": ["old_ref"],
    })
    image_session = SimpleNamespace(
        id=7,
        model="qwen/image-edit",
        mode="image",
        reference_file_id="old_ref",
        reference_file_ids='["old_ref"]',
        reference_url=None,
        last_generation_id=99,
    )
    session_obj = AsyncMock()
    repo_stub = SimpleNamespace(
        update_image_session_references=AsyncMock(),
        get_generation_by_id=AsyncMock(
            return_value=SimpleNamespace(id=99, user_id=42, source_feed_gen_id=None),
        ),
    )

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.handle_session_photo(
            message,
            state,
            session_obj,
            SimpleNamespace(id=42),
        )

    repo_stub.update_image_session_references.assert_awaited_once_with(
        session_obj,
        7,
        ["new_ref"],
        mode="image",
    )
    state.update_data.assert_awaited_once_with(
        image_file_id="new_ref",
        ref_file_ids=["new_ref"],
        reference_urls=[],
        reference_url=None,
        carryover_reference_urls=[],
        carryover_reference_url=None,
        remix_reference_url=None,
        image_session_id=7,
        mode="image",
        image_mode="image",
    )


@pytest.mark.asyncio
async def test_handle_session_prompt_promotes_stale_text_mode_when_refs_exist() -> None:
    message = SimpleNamespace(text="make a studio portrait", answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "mode": "text",
        "image_mode": "text",
        "ref_file_ids": ["ref_1"],
    })
    session_obj = AsyncMock()
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-2",
        mode="text",
        last_generation_id=None,
    )
    launch = AsyncMock(return_value=True)

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen._session_reference_url", AsyncMock(return_value="https://example.test/ref.jpg")),
        patch("bot.handlers.image_gen._launch_session_generation", launch),
    ):
        await image_gen.handle_session_prompt(
            message,
            state,
            session_obj,
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    assert image_session.mode == "image"
    session_obj.commit.assert_awaited_once()
    assert any(call.kwargs == {"mode": "image", "image_mode": "image"} for call in state.update_data.await_args_list)
    assert launch.await_args.kwargs["reference_url"] == "https://example.test/ref.jpg"


@pytest.mark.asyncio
async def test_handle_session_prompt_promotes_stale_text_mode_from_stored_refs() -> None:
    message = SimpleNamespace(text="make a studio portrait", answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "mode": "text",
        "image_mode": "text",
    })
    session_obj = AsyncMock()
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-2",
        mode="text",
        reference_file_id="ref_1",
        reference_file_ids='["ref_1"]',
        reference_url=None,
        last_generation_id=None,
    )
    launch = AsyncMock(return_value=True)

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen._session_reference_url", AsyncMock(return_value="https://example.test/ref.jpg")),
        patch("bot.handlers.image_gen._launch_session_generation", launch),
    ):
        await image_gen.handle_session_prompt(
            message,
            state,
            session_obj,
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    assert image_session.mode == "image"
    session_obj.commit.assert_awaited_once()
    assert any(call.kwargs == {"mode": "image", "image_mode": "image"} for call in state.update_data.await_args_list)
    assert launch.await_args.kwargs["reference_url"] == "https://example.test/ref.jpg"


@pytest.mark.asyncio
async def test_launch_session_generation_unlimited_records_zero_credits() -> None:
    source_message = AsyncMock()
    status_msg = AsyncMock()
    source_message.answer = AsyncMock(return_value=status_msg)
    state = AsyncMock()
    session = AsyncMock()
    db_user = SimpleNamespace(id=42, credits=0)
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-2",
        mode="text",
        aspect_ratio="1:1",
        quality="2K",
        count=1,
        reference_file_id=None,
        reference_file_ids=None,
    )
    generation = SimpleNamespace(id=99)
    charge = SimpleNamespace(allowed=True, charged_credits=0.0, unlimited=True)
    repo_stub = SimpleNamespace(
        resolve_image_model_cost=AsyncMock(return_value=SimpleNamespace(credits=4)),
        count_user_active_generations=AsyncMock(return_value=0),
        charge_image_generation=AsyncMock(return_value=charge),
        create_generation=AsyncMock(return_value=generation),
        update_image_session_last_prompt=AsyncMock(),
        update_generation_task=AsyncMock(),
    )
    generate_image = AsyncMock(return_value=SimpleNamespace(task_id="task_1"))

    with (
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.image_service.generate_image", generate_image),
    ):
        ok = await image_gen._launch_session_generation(
            source_message=source_message,
            state=state,
            session=session,
            db_user=db_user,
            image_session=image_session,
            prompt="free portrait",
            action_type=image_gen.ImageGenerationAction.initial,
            reference_url=None,
            parent_generation_id=None,
            launching_text="launching",
            queued_text="queued",
        )

    assert ok is True
    repo_stub.charge_image_generation.assert_awaited_once_with(
        session,
        user_id=42,
        model_key="nano-banana-2",
        amount=4.0,
    )
    assert repo_stub.create_generation.await_args.args[5] == 0.0

@pytest.mark.asyncio
async def test_launch_session_generation_allows_dual_mode_model_without_reference() -> None:
    source_message = AsyncMock()
    status_msg = AsyncMock()
    source_message.answer = AsyncMock(return_value=status_msg)
    state = AsyncMock()
    session = AsyncMock()
    db_user = SimpleNamespace(id=42)
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="text",
        aspect_ratio="1:1",
        quality="2K",
        count=1,
        reference_file_id=None,
        reference_file_ids=None,
    )
    generation = SimpleNamespace(id=99)
    repo_stub = SimpleNamespace(
        resolve_image_model_cost=AsyncMock(return_value=SimpleNamespace(credits=4)),
        count_user_active_generations=AsyncMock(return_value=0),
        charge_image_generation=AsyncMock(
            return_value=SimpleNamespace(allowed=True, charged_credits=4, unlimited=False)
        ),
        create_generation=AsyncMock(return_value=generation),
        update_image_session_last_prompt=AsyncMock(),
        update_generation_task=AsyncMock(),
    )
    generate_image = AsyncMock(return_value=SimpleNamespace(task_id="task_1"))

    with (
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.image_service.generate_image", generate_image),
    ):
        ok = await image_gen._launch_session_generation(
            source_message=source_message,
            state=state,
            session=session,
            db_user=db_user,
            image_session=image_session,
            prompt="portrait",
            action_type=image_gen.ImageGenerationAction.initial,
            reference_url=None,
            parent_generation_id=None,
            launching_text="launching",
            queued_text="queued",
        )

    assert ok is True
    generate_image.assert_awaited_once()
    assert generate_image.await_args.kwargs["image_url"] is None
    repo_stub.update_generation_task.assert_awaited_once_with(session, generation.id, "task_1")
    queued_markup = status_msg.edit_text.await_args.kwargs["reply_markup"]
    queued_buttons = [button for row in queued_markup.inline_keyboard for button in row]
    copy_button = next(button for button in queued_buttons if button.text == "📋 Скопировать промпт")
    assert copy_button.copy_text.text == "portrait"
    texts = {button.text for button in queued_buttons}
    assert "📤 В ленту" in texts
    assert "📚 В библиотеку" in texts


@pytest.mark.asyncio
async def test_launch_session_generation_clears_self_feed_source() -> None:
    source_message = AsyncMock()
    status_msg = AsyncMock()
    source_message.answer = AsyncMock(return_value=status_msg)
    state = AsyncMock()
    session = AsyncMock()
    db_user = SimpleNamespace(id=42)
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="text",
        aspect_ratio="1:1",
        quality="2K",
        count=1,
        reference_file_id=None,
        reference_file_ids=None,
    )
    generation = SimpleNamespace(id=99)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(return_value=SimpleNamespace(id=77, user_id=42)),
        resolve_image_model_cost=AsyncMock(return_value=SimpleNamespace(credits=4)),
        count_user_active_generations=AsyncMock(return_value=0),
        charge_image_generation=AsyncMock(
            return_value=SimpleNamespace(allowed=True, charged_credits=4, unlimited=False)
        ),
        create_generation=AsyncMock(return_value=generation),
        update_image_session_last_prompt=AsyncMock(),
        update_generation_task=AsyncMock(),
    )
    generate_image = AsyncMock(return_value=SimpleNamespace(task_id="task_1"))

    with (
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.image_service.generate_image", generate_image),
    ):
        ok = await image_gen._launch_session_generation(
            source_message=source_message,
            state=state,
            session=session,
            db_user=db_user,
            image_session=image_session,
            prompt="portrait",
            action_type=image_gen.ImageGenerationAction.initial,
            reference_url=None,
            parent_generation_id=88,
            source_feed_gen_id=77,
            launching_text="launching",
            queued_text="queued",
        )

    assert ok is True
    assert repo_stub.create_generation.await_args.kwargs["source_feed_gen_id"] is None
    queued_markup = status_msg.edit_text.await_args.kwargs["reply_markup"]
    texts = {button.text for row in queued_markup.inline_keyboard for button in row}
    assert "📤 В ленту" in texts
    assert "📚 В библиотеку" in texts


@pytest.mark.asyncio
async def test_launch_session_generation_hides_prompt_but_keeps_publish_for_repeat() -> None:
    source_message = AsyncMock()
    status_msg = AsyncMock()
    source_message.answer = AsyncMock(return_value=status_msg)
    state = AsyncMock()
    session = AsyncMock()
    db_user = SimpleNamespace(id=42)
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="text",
        aspect_ratio="1:1",
        quality="2K",
        count=1,
        reference_file_id=None,
        reference_file_ids=None,
    )
    generation = SimpleNamespace(id=99)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(return_value=SimpleNamespace(id=88, user_id=42, input_params="{}")),
        resolve_image_model_cost=AsyncMock(return_value=SimpleNamespace(credits=4)),
        count_user_active_generations=AsyncMock(return_value=0),
        charge_image_generation=AsyncMock(
            return_value=SimpleNamespace(allowed=True, charged_credits=4, unlimited=False)
        ),
        create_generation=AsyncMock(return_value=generation),
        update_image_session_last_prompt=AsyncMock(),
        update_generation_task=AsyncMock(),
    )
    generate_image = AsyncMock(return_value=SimpleNamespace(task_id="task_1"))

    with (
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.image_service.generate_image", generate_image),
    ):
        ok = await image_gen._launch_session_generation(
            source_message=source_message,
            state=state,
            session=session,
            db_user=db_user,
            image_session=image_session,
            prompt="repeat prompt",
            action_type=image_gen.ImageGenerationAction.repeat,
            reference_url=None,
            parent_generation_id=88,
            launching_text="launching",
            queued_text="queued",
        )

    assert ok is True
    repo_stub.get_generation_by_id.assert_awaited_once_with(session, 88)
    queued_markup = status_msg.edit_text.await_args.kwargs["reply_markup"]
    texts = {button.text for row in queued_markup.inline_keyboard for button in row}
    assert "📋 Скопировать промпт" not in texts
    assert "📋 Показать промпт" not in texts
    assert "📤 В ленту" in texts
    assert "📚 В библиотеку" in texts


@pytest.mark.asyncio
async def test_session_repeat_uses_last_generation_source_not_stale_state() -> None:
    call = SimpleNamespace(data="img_variation", message=SimpleNamespace(), answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"source_feed_gen_id": 77})
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="text",
        aspect_ratio="1:1",
        count=1,
        quality="2K",
        reference_file_id=None,
        reference_file_ids=None,
    )
    last_gen = SimpleNamespace(id=99, prompt="own prompt", source_feed_gen_id=None)
    repo_stub = SimpleNamespace(get_last_session_generation=AsyncMock(return_value=last_gen))

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, None))),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
    ):
        await image_gen.cb_image_session_repeat(
            call,
            AsyncMock(),
            state,
            SimpleNamespace(id=42),
            AsyncMock(),
        )

    assert state.update_data.await_args.kwargs["pending_source_feed_gen_id"] is None


@pytest.mark.asyncio
async def test_session_remix_uses_parent_source_not_stale_state() -> None:
    call = SimpleNamespace(data="img_session:remix:99", message=SimpleNamespace(), answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"source_feed_gen_id": 77})
    image_session = SimpleNamespace(
        id=7,
        model="wan/2-7-image-pro",
        mode="image",
        last_generation_id=99,
        last_result_url="https://example.test/session.jpg",
        reference_url=None,
    )
    parent_gen = SimpleNamespace(
        id=99,
        user_id=42,
        result_url="https://example.test/own.jpg",
        source_feed_gen_id=None,
    )
    repo_stub = SimpleNamespace(get_generation_by_id=AsyncMock(return_value=parent_gen))

    with (
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 99))),
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()) as edit_message,
    ):
        await image_gen.cb_image_session_remix(
            call,
            AsyncMock(),
            state,
            SimpleNamespace(id=42),
        )

    assert state.update_data.await_args.kwargs["source_feed_gen_id"] is None
    markup = edit_message.await_args.kwargs["reply_markup"]
    texts = {button.text for row in markup.inline_keyboard for button in row}
    assert "📤 В ленту" in texts
    assert "📚 В библиотеку" in texts


@pytest.mark.asyncio
async def test_gen_library_allows_self_feed_source() -> None:
    call = SimpleNamespace(data="gen:library:10424", answer=AsyncMock())
    session_obj = AsyncMock()
    gen = SimpleNamespace(id=10424, user_id=42, source_feed_gen_id=10395)
    source = SimpleNamespace(id=10395, user_id=42)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(side_effect=[gen, source]),
        share_to_library=AsyncMock(return_value=gen),
    )

    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen.cb_gen_library(call, session_obj, SimpleNamespace(id=42))

    repo_stub.share_to_library.assert_awaited_once_with(session_obj, 10424, 42)


@pytest.mark.asyncio
async def test_gen_share_labels_video_posts() -> None:
    call = SimpleNamespace(
        data="gen:share:77",
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock(), chat=SimpleNamespace(type="private")),
    )
    session_obj = AsyncMock()
    existing = SimpleNamespace(id=77, user_id=42, source_feed_gen_id=None)
    shared = SimpleNamespace(id=77, gen_type=GenerationType.video)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(return_value=existing),
        share_to_feed=AsyncMock(return_value=shared),
    )
    bot = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="TestBot"))

    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen.cb_gen_share(
            call,
            session_obj,
            SimpleNamespace(id=42, referral_code="REF"),
            bot,
        )

    text = call.message.answer.await_args.args[0]
    assert "Видео добавлено в ленту" in text
    assert "Фото добавлено" not in text
    assert call.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "cs:begin:77"



@pytest.mark.asyncio
async def test_gen_share_allows_video_derived_from_other_feed_post() -> None:
    call = SimpleNamespace(
        data="gen:share:78",
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock(), chat=SimpleNamespace(type="private")),
    )
    session_obj = AsyncMock()
    existing = SimpleNamespace(
        id=78,
        user_id=42,
        gen_type=GenerationType.video,
        source_feed_gen_id=12,
    )
    shared = SimpleNamespace(id=78, gen_type=GenerationType.video)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(return_value=existing),
        share_to_feed=AsyncMock(return_value=shared),
    )
    bot = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="TestBot"))

    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen.cb_gen_share(
            call,
            session_obj,
            SimpleNamespace(id=42, referral_code="REF"),
            bot,
        )

    repo_stub.share_to_feed.assert_awaited_once_with(session_obj, 78, 42)
    assert "Видео добавлено в ленту" in call.message.answer.await_args.args[0]
    assert call.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "cs:begin:78"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "gen_type", "source", "chat_type", "expect_share"),
    [
        ("happywan", GenerationType.video, None, "private", True),
        ("happywan", GenerationType.video, 12, "private", True),
        ("nano-banana-pro", GenerationType.image, None, "private", True),
        ("happywan", GenerationType.video, None, "group", False),
        ("music", GenerationType.music, None, "private", False),
    ],
)
async def test_publish_success_uses_channel_share_not_repeat_settings(
    model, gen_type, source, chat_type, expect_share
) -> None:
    call = SimpleNamespace(
        data="gen:share:ok:99",
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock(), chat=SimpleNamespace(type=chat_type)),
    )
    existing = SimpleNamespace(id=99, user_id=42, source_feed_gen_id=source, model=model,
                               gen_type=gen_type, is_public_feed=False)
    published = SimpleNamespace(id=99, model=model, gen_type=gen_type, source_feed_gen_id=source)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(return_value=existing),
        share_to_feed=AsyncMock(return_value=published),
    )
    bot = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="TestBot"))
    session = AsyncMock()
    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen.cb_gen_share(call, session, SimpleNamespace(id=42, referral_code="REF"), bot)
    repo_stub.share_to_feed.assert_awaited_once_with(session, 99, 42)
    markup = call.message.answer.await_args.kwargs["reply_markup"]
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert all(button.text != "Настроить повторы HappyWan" for button in buttons)
    assert any(button.callback_data == "cs:begin:99" for button in buttons) is expect_share
    assert "start=ref_REF__feed_99" in call.message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_happywan_publish_confirmation_is_still_required() -> None:
    call = SimpleNamespace(
        data="gen:share:99",
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock(), chat=SimpleNamespace(type="private")),
    )
    existing = SimpleNamespace(id=99, user_id=42, source_feed_gen_id=None, model="happywan",
                               gen_type=GenerationType.video, is_public_feed=False)
    repo_stub = SimpleNamespace(
        get_generation_by_id=AsyncMock(return_value=existing),
        share_to_feed=AsyncMock(),
    )
    with patch("bot.handlers.image_gen.repo", new=repo_stub):
        await image_gen.cb_gen_share(call, AsyncMock(), SimpleNamespace(id=42), AsyncMock())
    repo_stub.share_to_feed.assert_not_awaited()
    markup = call.message.answer.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "gen:share:ok:99"


@pytest.mark.asyncio
async def test_reprompt_image_restores_session_and_clears_feed_source() -> None:
    call = SimpleNamespace(
        data="reprompt:image:777",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    gen = SimpleNamespace(
        id=777,
        user_id=42,
        model="nano-banana-pro",
        gen_type=GenerationType.image,
        prompt="hidden prompt",
        source_feed_gen_id=88,
    )
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="image",
        aspect_ratio="9:16",
        quality="2K",
        count=1,
        reference_file_id="face_ref",
        reference_file_ids='["face_ref"]',
    )
    repo_stub = SimpleNamespace(get_generation_by_id=AsyncMock(return_value=gen))

    with (
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 777))),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()) as edit_message,
    ):
        await image_gen.cb_reprompt_image(
            call,
            AsyncMock(),
            state,
            SimpleNamespace(id=42),
    )

    state.set_state.assert_awaited_with(image_gen.ImageGenFSM.session_active)
    assert any(call.kwargs.get("source_feed_gen_id") is None for call in state.update_data.await_args_list)
    assert "Новый промпт" in edit_message.await_args.args[1]
    markup = edit_message.await_args.kwargs["reply_markup"]
    texts = {button.text for row in markup.inline_keyboard for button in row}
    assert "📤 В ленту" not in texts


@pytest.mark.asyncio
async def test_reparams_image_opens_session_settings() -> None:
    call = SimpleNamespace(
        data="reparams:image:777",
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    state = AsyncMock()
    gen = SimpleNamespace(
        id=777,
        user_id=42,
        model="nano-banana-pro",
        gen_type=GenerationType.image,
        prompt="own prompt",
        source_feed_gen_id=None,
    )
    image_session = SimpleNamespace(
        id=7,
        model="nano-banana-pro",
        mode="text",
        aspect_ratio="9:16",
        quality="2K",
        count=1,
        reference_file_id=None,
        reference_file_ids=None,
    )
    repo_stub = SimpleNamespace(get_generation_by_id=AsyncMock(return_value=gen))

    with (
        patch("bot.handlers.image_gen.get_nano2_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus"))),
        patch("bot.handlers.image_gen.repo", new=repo_stub),
        patch("bot.handlers.image_gen._resolve_image_session", AsyncMock(return_value=(image_session, 777))),
        patch("bot.handlers.image_gen.safe_edit_message", AsyncMock()) as edit_message,
    ):
        await image_gen.cb_reparams_image(
            call,
            AsyncMock(),
            state,
            SimpleNamespace(id=42),
        )

    state.set_state.assert_awaited_with(image_gen.ImageGenFSM.session_active)
    assert "Настройки активной серии" in edit_message.await_args.args[1]
    markup = edit_message.await_args.kwargs["reply_markup"]
    callbacks = {button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data}
    assert f"img_sset:model:{image_session.id}" in callbacks
