"""Тесты хендлеров video_gen — покрытие видео-флоу."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.video_reference_billing import VideoSeconds
from bot.handlers import video_gen
from bot.states import VideoGenFSM
from db.models import GenerationType
from tests.factories import make_callback, make_message

# ── Helpers ──────────────────────────────────────────────────────────────────

def _make_video_model_cost(model_key="kling-3.0/video", credits=8, display_name="Kling 3.0"):
    return SimpleNamespace(
        model_key=model_key, display_name=display_name,
        credits=credits, gen_type=GenerationType.video,
    )


def _fake_state(**initial: object):
    """
    FSMContext-стаб:
    • get_data()  → настоящий мутабельный dict,
    • update_data() — AsyncMock с side_effect (отслеживает вызовы И мутирует dict),
    • set_state()  — AsyncMock (await-able + assertions).
    """
    real_data = dict(initial)

    async def _do_update(**kwargs: object) -> None:
        real_data.update(kwargs)

    state = AsyncMock()
    state.get_data = AsyncMock(return_value=real_data)
    state.update_data = AsyncMock(side_effect=_do_update)
    state.set_state = AsyncMock()
    return state


# ── menu:video / menu:genjutsu ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cb_genjutsu_menu_opens_dedicated_flow_when_configured() -> None:
    call = make_callback(data="menu:genjutsu")
    call.answer = AsyncMock()
    mock_state = _fake_state()
    costs = [
        _make_video_model_cost(
            video_gen.GENJUTSU_MODEL_KEYS[0],
            16,
            "🥷 Genjutsu · Перенос движения",
        ),
        _make_video_model_cost(
            video_gen.GENJUTSU_MODEL_KEYS[1],
            16,
            "🥷 Genjutsu · Замена объекта",
        ),
    ]
    with patch(
        "bot.handlers.video_gen.repo",
        AsyncMock(get_all_model_costs=AsyncMock(return_value=costs)),
    ):
        with patch("bot.handlers.video_gen.is_genjutsu_configured", return_value=True):
            with patch("bot.handlers.video_gen.safe_edit_message", AsyncMock()) as edit:
                await video_gen.cb_genjutsu_menu(call, AsyncMock(), mock_state)

    mock_state.set_state.assert_awaited_once_with(VideoGenFSM.model_select)
    text = edit.await_args.args[1]
    markup = edit.await_args.kwargs["reply_markup"]
    callbacks = [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "Перенос движения" in text
    assert "Замена объекта" in text
    assert callbacks == [
        f"vid_model:{video_gen.GENJUTSU_MODEL_KEYS[0]}",
        f"vid_model:{video_gen.GENJUTSU_MODEL_KEYS[1]}",
        "gjreplace:start",
        "menu:create",
    ]


@pytest.mark.asyncio
async def test_cb_genjutsu_menu_admin_preview_blocks_launch_without_credentials() -> None:
    call = make_callback(data="menu:genjutsu")
    call.answer = AsyncMock()
    mock_state = _fake_state()
    costs = [
        _make_video_model_cost(video_gen.GENJUTSU_MODEL_KEYS[0], 16),
        _make_video_model_cost(video_gen.GENJUTSU_MODEL_KEYS[1], 16),
    ]
    with patch(
        "bot.handlers.video_gen.repo",
        AsyncMock(get_all_model_costs=AsyncMock(return_value=costs)),
    ):
        with patch("bot.handlers.video_gen.is_genjutsu_configured", return_value=False):
            with patch("bot.handlers.video_gen.safe_edit_message", AsyncMock()) as edit:
                await video_gen.cb_genjutsu_menu(call, AsyncMock(), mock_state)

    text = edit.await_args.args[1]
    markup = edit.await_args.kwargs["reply_markup"]
    callbacks = [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "Часть инструментов недоступна" in text
    assert callbacks == ["genjutsu:unavailable", "genjutsu:unavailable", "gjreplace:start", "menu:create"]


@pytest.mark.asyncio
async def test_cb_video_menu_opens_menu() -> None:
    call = make_callback(data="menu:video")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    await video_gen.cb_video_menu(call, AsyncMock(), AsyncMock())
    call.message.edit_text.assert_awaited_once()
    assert "Генерация видео" in call.message.edit_text.call_args[0][0]
    call.answer.assert_awaited_once()


# ── vid_group ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cb_video_group_shows_models() -> None:
    call = make_callback(data="vid_group:fast")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    mock_costs = [
        _make_video_model_cost("kling-3.0/video", 8),
        _make_video_model_cost("kling-2.6/text-to-video", 5),
    ]
    with patch("bot.handlers.video_gen.repo", AsyncMock(get_all_model_costs=AsyncMock(return_value=mock_costs))):
        await video_gen.cb_video_group(call, AsyncMock(), _fake_state())
    call.message.edit_text.assert_awaited_once()


# ── vid_model ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cb_video_model_insufficient_credits(active_topup_plan) -> None:
    call = make_callback(data="vid_model:kling-3.0/video")
    call.answer = AsyncMock()
    call.message.answer = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=5, language="ru")
    mock_cost = _make_video_model_cost("kling-3.0/video", credits=8)
    with patch("bot.handlers.video_gen.repo", AsyncMock(resolve_video_model_cost=AsyncMock(return_value=mock_cost))):
        await video_gen.cb_video_model(call, AsyncMock(), _fake_state(), mock_db_user)
    call.answer.assert_awaited_once()
    assert "Недостаточно" in call.message.answer.call_args.args[0]
    call.message.answer.assert_awaited_once()
    markup = call.message.answer.await_args.kwargs["reply_markup"]
    assert any(button.callback_data == active_topup_plan for row in markup.inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_cb_video_model_grok_uses_per_second_price() -> None:
    call = make_callback(data="vid_model:grok-imagine/text-to-video")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=300, language="ru")
    mock_cost = _make_video_model_cost("grok-imagine/text-to-video", credits=35, display_name="Grok T2V")
    mock_state = _fake_state()
    with patch("bot.handlers.video_gen.repo", AsyncMock(resolve_video_model_cost=AsyncMock(return_value=mock_cost))):
        with patch("bot.handlers.video_gen.video_params_kb", return_value=MagicMock()):
            await video_gen.cb_video_model(call, AsyncMock(), mock_state, mock_db_user)
    mock_state.set_state.assert_called_once_with(VideoGenFSM.params_select)


@pytest.mark.asyncio
async def test_cb_video_model_no_cost_found() -> None:
    call = make_callback(data="vid_model:unknown_model")
    call.answer = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    with patch("bot.handlers.video_gen.repo", AsyncMock(resolve_video_model_cost=AsyncMock(return_value=None))):
        await video_gen.cb_video_model(call, AsyncMock(), _fake_state(), mock_db_user)
    call.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_cb_video_model_single_mode() -> None:
    """kling-2.6/text-to-video has only 'text' mode — goes to params directly."""
    call = make_callback(data="vid_model:kling-2.6/text-to-video")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    mock_cost = _make_video_model_cost("kling-2.6/text-to-video", credits=5, display_name="Kling 2.6 T2V")
    mock_state = _fake_state(
        model_key="kling-2.6/text-to-video", duration=5,
        aspect_ratio="16:9", resolution="720p", grok_mode=None,
    )
    with patch("bot.handlers.video_gen.repo", AsyncMock(resolve_video_model_cost=AsyncMock(return_value=mock_cost))):
        with patch("bot.handlers.video_gen.video_params_kb", return_value=MagicMock()):
            await video_gen.cb_video_model(call, AsyncMock(), mock_state, mock_db_user)
    mock_state.set_state.assert_called_once_with(VideoGenFSM.params_select)


@pytest.mark.asyncio
async def test_cb_video_model_feed_repeat_rejects_image_only_model() -> None:
    call = make_callback(data="vid_model:kling-3.0/video")
    call.answer = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    mock_cost = _make_video_model_cost("kling-3.0/video", credits=8, display_name="Kling 3.0")
    mock_state = _fake_state(
        feed_use_gen_type="video",
        feed_use_prompt="hidden prompt",
        feed_force_reference=True,
    )

    with patch("bot.handlers.video_gen.repo", AsyncMock(resolve_video_model_cost=AsyncMock(return_value=mock_cost))):
        with patch("bot.handlers.video_gen.safe_edit_message", AsyncMock()) as edit:
            await video_gen.cb_video_model(call, AsyncMock(), mock_state, mock_db_user)

    mock_state.update_data.assert_not_awaited()
    mock_state.set_state.assert_not_awaited()
    edit.assert_not_awaited()
    assert "поддержкой исходного видео" in call.answer.await_args.args[0]
    assert call.answer.await_args.kwargs["show_alert"] is True


# ── vid_mode ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cb_video_mode_selects_mode() -> None:
    """kling-3.0 has both text and image modes → goes to params_select."""
    call = make_callback(data="vid_mode:text:kling-3.0/video")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    mock_state = _fake_state(
        model_key="kling-3.0/video", duration=5,
        aspect_ratio="16:9", resolution="2K", grok_mode=None,
    )
    mock_cost = _make_video_model_cost("kling-3.0/video", 10, "Kling 3.0")
    with patch("bot.handlers.video_gen.repo", AsyncMock(get_model_cost=AsyncMock(return_value=mock_cost))):
        with patch("bot.handlers.video_gen.video_params_kb", return_value=MagicMock()):
            await video_gen.cb_video_mode(call, mock_state, AsyncMock())
    mock_state.update_data.assert_awaited_once()
    mock_state.set_state.assert_called_with(VideoGenFSM.params_select)


# ── handle_video_upload ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_handle_video_upload_wrong_step() -> None:
    msg = make_message(text="test")
    msg.video = MagicMock()
    msg.video.duration = 10
    msg.video.file_id = "file_123"
    msg.answer = AsyncMock()
    mock_state = AsyncMock()
    mock_state.get_data = AsyncMock(return_value={"motion_step": "person", "model_key": "kling-2.6/motion-control"})
    await video_gen.handle_video_upload(msg, mock_state, AsyncMock(), SimpleNamespace(id=42, credits=500, language="ru"), AsyncMock())
    msg.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_video_upload_insufficient_credits(active_topup_plan) -> None:
    msg = make_message(text="test")
    msg.video = MagicMock()
    msg.video.duration = 60
    msg.video.file_id = "file_123"
    msg.answer = AsyncMock()
    mock_state = AsyncMock()
    mock_state.get_data = AsyncMock(return_value={"motion_step": "video_url", "model_key": "kling-3.0/video", "credits": 10})
    mock_db_user = SimpleNamespace(id=42, credits=50, language="ru")
    mock_cost = _make_video_model_cost("kling-3.0/video", credits=10)
    with patch("bot.handlers.video_gen.repo", AsyncMock(resolve_video_model_cost=AsyncMock(return_value=mock_cost))):
        await video_gen.handle_video_upload(msg, mock_state, AsyncMock(), mock_db_user, AsyncMock())
    msg.answer.assert_awaited_once()
    assert "недостаточно" in msg.answer.call_args[0][0].lower()
    markup = msg.answer.await_args.kwargs["reply_markup"]
    assert any(button.callback_data == active_topup_plan for row in markup.inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_genjutsu_rejects_short_source_before_upload_or_billing() -> None:
    msg = make_message(text="test")
    msg.video = MagicMock()
    msg.video.duration = 2
    msg.video.file_id = "short_video"
    msg.answer = AsyncMock()
    state = _fake_state(
        model_key=video_gen.GENJUTSU_MODEL_KEYS[0],
        mode="image",
        genjutsu_step="video",
    )

    with patch("bot.handlers.video_gen.mirror_telegram_file", AsyncMock()) as mirror:
        await video_gen.handle_video_upload(
            msg, state, AsyncMock(),
            SimpleNamespace(id=42, credits=500, language="ru"), AsyncMock(),
        )

    assert "от 4 до 30 секунд" in msg.answer.await_args.args[0]
    mirror.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_video_upload_accepts_gemini_omni_video_mode() -> None:
    msg = make_message(text="test")
    msg.video = MagicMock()
    msg.video.duration = 9
    msg.video.file_id = "video_123"
    msg.answer = AsyncMock()
    mock_state = _fake_state(
        model_key="gemini-omni-video",
        mode="video",
        duration=4,
        aspect_ratio="16:9",
        resolution="720p",
        credits=90,
    )
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    mock_cost = _make_video_model_cost("gemini-omni-video", credits=240, display_name="Gemini Omni")

    with patch("bot.handlers.video_gen.repo", SimpleNamespace(
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        get_model_cost=AsyncMock(return_value=mock_cost),
    )):
        with patch("bot.handlers.video_gen.mirror_telegram_file", AsyncMock(return_value="https://cdn.test/video.mp4")):
            await video_gen.handle_video_upload(msg, mock_state, MagicMock(), mock_db_user, MagicMock())

    mock_state.set_state.assert_awaited_with(VideoGenFSM.params_select)
    updated = await mock_state.get_data()
    assert updated["reference_video_url"] == "https://cdn.test/video.mp4"
    assert updated["video_clip_end"] == 9


@pytest.mark.asyncio
async def test_handle_omni_ids_input_rejects_multiple_audio_ids() -> None:
    msg = make_message(text="audio_1,audio_2")
    msg.answer = AsyncMock()
    mock_state = _fake_state(
        model_key="gemini-omni-video",
        omni_input_target="audio",
    )

    await video_gen.handle_omni_ids_input(msg, mock_state, AsyncMock())

    msg.answer.assert_awaited_once()
    assert "audio_ids supports at most 1" in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_cb_vpar_next_feed_video_repeat_rejects_model_without_video_input() -> None:
    call = make_callback(data="vpar_next")
    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    call.message.answer = AsyncMock(return_value=status_msg)
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    mock_state = _fake_state(
        model_key="kling-3.0/video",
        duration=5,
        aspect_ratio="16:9",
        resolution="1080p",
        mode="image",
        credits=8,
        grok_mode="normal",
        image_file_id="photo_1",
        ref_file_ids=["photo_1"],
        feed_use_gen_type="video",
        feed_use_prompt="hidden source prompt",
        feed_use_gen_id=88,
        source_feed_gen_id=88,
    )
    mock_cost = _make_video_model_cost("kling-3.0/video", 8, "Kling 3.0")
    mock_gen = SimpleNamespace(id=103, task_id=None, model="kling-3.0/video")
    repo_stub = AsyncMock(
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        get_generation_by_id=AsyncMock(return_value=SimpleNamespace(id=88, user_id=99)),
        get_public_feed_generation=AsyncMock(return_value=SimpleNamespace(
            id=88, user_id=99, gen_type=GenerationType.video, prompt="hidden source prompt",
            result_url="https://cdn.test/source.mp4", result_urls=None,
        )),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )

    with patch("bot.handlers.video_gen.repo", repo_stub):
        with patch("bot.handlers.video_gen.mirror_telegram_file", AsyncMock(return_value="https://cdn.test/ref.jpg")):
            with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
                generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_feed", provider="kieai", uses_webhook=True)),
                get_poll_fn=MagicMock(),
            )) as mock_video_service:
                await video_gen.cb_vpar_next(call, mock_state, mock_session, mock_db_user, mock_bot)
                await video_gen.handle_feed_repeat_edit(
                    SimpleNamespace(text="-", answer=call.message.answer),
                    mock_state, mock_session, mock_db_user, mock_bot,
                )

    repo_stub.spend_credits.assert_not_awaited()
    repo_stub.create_generation.assert_not_awaited()
    mock_video_service.generate_video.assert_not_awaited()
    assert "исходное фото или видео" in call.message.answer.await_args.args[0]
    assert "hidden source prompt" not in call.message.answer.await_args.args[0]
    mock_state.clear.assert_not_awaited()


# ── handle_image_upload ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_handle_image_upload_motion_person_step() -> None:
    msg = make_message(text="test")
    msg.photo = [MagicMock()]
    msg.photo[0].file_size = 1000
    msg.photo[0].file_id = "photo_123"
    msg.answer = AsyncMock()
    mock_state = AsyncMock()
    mock_state.get_data = AsyncMock(return_value={"model_key": "kling-2.6/motion-control", "motion_step": "person"})

    async def fake_mirror(*a, **kw):
        return "https://storage.example.com/photo_123.jpg"

    with patch("bot.handlers.video_gen.mirror_telegram_file", side_effect=fake_mirror):
        await video_gen.handle_image_upload(msg, mock_state, AsyncMock())
    assert mock_state.update_data.call_args[1].get("motion_step") == "video_url"


@pytest.mark.asyncio
async def test_handle_image_upload_gemini_omni_collects_multiple_refs() -> None:
    msg = make_message(text="test")
    msg.photo = [SimpleNamespace(file_size=1000, file_id="photo_1")]
    msg.answer = AsyncMock()
    mock_state = _fake_state(
        model_key="gemini-omni-video",
        mode="image",
        duration=4,
        aspect_ratio="16:9",
        resolution="720p",
        ref_file_ids=["photo_0"],
    )
    mock_cost = _make_video_model_cost("gemini-omni-video", credits=90, display_name="Gemini Omni")

    with patch("bot.handlers.video_gen.repo", SimpleNamespace(get_model_cost=AsyncMock(return_value=mock_cost))):
        await video_gen.handle_image_upload(msg, mock_state, AsyncMock())

    updated = await mock_state.get_data()
    assert updated["image_file_id"] == "photo_0"
    assert updated["ref_file_ids"] == ["photo_0", "photo_1"]
    msg.answer.assert_awaited_once()
    assert "Фото 2/7" in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_handle_video_prompt_passes_all_gemini_omni_image_refs() -> None:
    msg = make_message(text="multiref video")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="gemini-omni-video",
        duration=4,
        aspect_ratio="16:9",
        resolution="720p",
        mode="image",
        credits=90,
        grok_mode="normal",
        image_file_id="photo_1",
        ref_file_ids=["photo_1", "photo_2", "photo_3"],
    )
    mock_cost = _make_video_model_cost("gemini-omni-video", 90, "Gemini Omni")
    mock_gen = SimpleNamespace(id=103, task_id=None, model="gemini-omni-video")

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )):
        with patch("bot.handlers.video_gen.mirror_telegram_file", AsyncMock(side_effect=[
            "https://cdn.test/1.jpg",
            "https://cdn.test/2.jpg",
            "https://cdn.test/3.jpg",
        ])):
            with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
                generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_omni_refs", provider="kieai")),
                get_poll_fn=MagicMock(),
            )) as mock_video_service:
                await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    assert mock_video_service.generate_video.await_args.kwargs["image_url"] == [
        "https://cdn.test/1.jpg",
        "https://cdn.test/2.jpg",
        "https://cdn.test/3.jpg",
    ]


@pytest.mark.asyncio
async def test_regen_video_restores_kie_image_refs() -> None:
    call = make_callback(data="regen:video:777")
    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    call.message.answer = AsyncMock(return_value=status_msg)
    mock_state = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    prev = SimpleNamespace(
        id=777,
        user_id=42,
        model="gemini-omni-video",
        prompt="same prompt",
        task_id="task_prev",
        source_feed_gen_id=None,
    )
    mock_cost = _make_video_model_cost("gemini-omni-video", 90, "Gemini Omni")
    new_gen = SimpleNamespace(id=778, task_id=None, model="gemini-omni-video")
    status_payload = {
        "data": {
            "param": {
                "input": {
                    "duration": "8",
                    "aspect_ratio": "9:16",
                    "resolution": "720p",
                    "image_urls": ["https://cdn.test/a.jpg", "https://cdn.test/b.jpg"],
                    "audio_ids": ["audio_1"],
                    "prompt": "same prompt",
                }
            }
        }
    }

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        get_generation_by_id=AsyncMock(return_value=prev),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=new_gen),
        update_generation_task=AsyncMock(),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )):
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            kieai_client=SimpleNamespace(get_task_status=AsyncMock(return_value=status_payload)),
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_new", provider="kieai", uses_webhook=True)),
            get_poll_fn=MagicMock(),
        )) as mock_video_service:
            await video_gen.cb_regen_video(call, AsyncMock(), mock_state, mock_db_user, AsyncMock())

    kwargs = mock_video_service.generate_video.await_args.kwargs
    assert kwargs["image_url"] == ["https://cdn.test/a.jpg", "https://cdn.test/b.jpg"]
    assert kwargs["duration"] == 8
    assert kwargs["aspect_ratio"] == "9:16"
    assert kwargs["audio_ids"] == ["audio_1"]


@pytest.mark.asyncio
async def test_regen_video_restores_reference_image_urls_for_dual_mode_model() -> None:
    call = make_callback(data="regen:video:777")
    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    call.message.answer = AsyncMock(return_value=status_msg)
    mock_state = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    prev = SimpleNamespace(
        id=777,
        user_id=42,
        model="bytedance/seedance-2",
        prompt="same face prompt",
        task_id="task_prev",
        source_feed_gen_id=None,
        input_params=None,
        parent_generation_id=None,
    )
    mock_cost = _make_video_model_cost("bytedance/seedance-2", 8, "Seedance 2")
    new_gen = SimpleNamespace(id=778, task_id=None, model="bytedance/seedance-2")
    status_payload = {
        "data": {
            "param": {
                "input": {
                    "duration": 5,
                    "aspect_ratio": "9:16",
                    "resolution": "720p",
                    "reference_image_urls": [
                        "https://cdn.test/face-a.jpg",
                        "https://cdn.test/face-b.jpg",
                    ],
                }
            }
        }
    }

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        get_generation_by_id=AsyncMock(return_value=prev),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=new_gen),
        update_generation_task=AsyncMock(),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )) as mock_repo:
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            kieai_client=SimpleNamespace(get_task_status=AsyncMock(return_value=status_payload)),
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_new", provider="kieai", uses_webhook=True)),
            get_poll_fn=MagicMock(),
        )) as mock_video_service:
            await video_gen.cb_regen_video(call, AsyncMock(), mock_state, mock_db_user, AsyncMock())

    image_url = mock_video_service.generate_video.await_args.kwargs["image_url"]
    assert image_url == ["https://cdn.test/face-a.jpg", "https://cdn.test/face-b.jpg"]
    assert mock_repo.create_generation.await_args.kwargs["input_params"]["image_url"] == image_url


@pytest.mark.asyncio
async def test_regen_video_prefers_saved_input_params_when_provider_omits_refs() -> None:
    call = make_callback(data="regen:video:777")
    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    call.message.answer = AsyncMock(return_value=status_msg)
    mock_state = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    saved_params = {
        "mode": "image",
        "duration": 5,
        "aspect_ratio": "9:16",
        "resolution": "720p",
        "image_url": "https://cdn.test/saved-face.jpg",
    }
    prev = SimpleNamespace(
        id=777,
        user_id=42,
        model="bytedance/seedance-2",
        prompt="same face prompt",
        task_id="task_prev",
        source_feed_gen_id=None,
        input_params=saved_params,
        parent_generation_id=None,
    )
    mock_cost = _make_video_model_cost("bytedance/seedance-2", 8, "Seedance 2")
    new_gen = SimpleNamespace(id=778, task_id=None, model="bytedance/seedance-2")

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        get_generation_by_id=AsyncMock(return_value=prev),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=new_gen),
        update_generation_task=AsyncMock(),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )):
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            kieai_client=SimpleNamespace(get_task_status=AsyncMock(return_value={"data": {"param": {"input": {}}}})),
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_new", provider="kieai", uses_webhook=True)),
            get_poll_fn=MagicMock(),
        )) as mock_video_service:
            await video_gen.cb_regen_video(call, AsyncMock(), mock_state, mock_db_user, AsyncMock())

    assert mock_video_service.generate_video.await_args.kwargs["image_url"] == "https://cdn.test/saved-face.jpg"


@pytest.mark.asyncio
async def test_handle_video_prompt_persists_reference_input_params() -> None:
    msg = make_message(text="animate this face")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="bytedance/seedance-2",
        duration=5,
        aspect_ratio="9:16",
        resolution="720p",
        mode="image",
        credits=8,
        grok_mode="normal",
        image_file_id="photo_1",
        ref_file_ids=["photo_1"],
    )
    mock_cost = _make_video_model_cost("bytedance/seedance-2", 8, "Seedance 2")
    mock_gen = SimpleNamespace(id=778, task_id=None, model="bytedance/seedance-2")

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )) as mock_repo:
        with patch("bot.handlers.video_gen.mirror_telegram_file", AsyncMock(return_value="https://cdn.test/face.jpg")):
            with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
                generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_new", provider="kieai", uses_webhook=True)),
                get_poll_fn=MagicMock(),
            )):
                await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    input_params = mock_repo.create_generation.await_args.kwargs["input_params"]
    assert input_params["mode"] == "image"
    assert input_params["image_url"] == "https://cdn.test/face.jpg"


@pytest.mark.asyncio
async def test_reprompt_video_restores_params_and_waits_for_new_prompt() -> None:
    call = make_callback(data="reprompt:video:777")
    mock_state = _fake_state(source_feed_gen_id=999)
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    prev = SimpleNamespace(
        id=777,
        user_id=42,
        model="gemini-omni-video",
        gen_type=GenerationType.video,
        prompt="old hidden prompt",
        task_id="task_prev",
        source_feed_gen_id=88,
    )
    mock_cost = _make_video_model_cost("gemini-omni-video", 90, "Gemini Omni")
    status_payload = {
        "data": {
            "param": {
                "input": {
                    "duration": "8",
                    "aspect_ratio": "9:16",
                    "resolution": "720p",
                    "image_urls": ["https://cdn.test/a.jpg", "https://cdn.test/b.jpg"],
                    "audio_ids": ["audio_1"],
                }
            }
        }
    }

    with (
        patch("bot.handlers.video_gen.repo", AsyncMock(
            get_generation_by_id=AsyncMock(return_value=prev),
            resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        )),
        patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            kieai_client=SimpleNamespace(get_task_status=AsyncMock(return_value=status_payload)),
        )),
        patch("bot.handlers.video_gen.safe_edit_message", AsyncMock()) as edit_message,
    ):
        await video_gen.cb_reprompt_video(call, AsyncMock(), mock_state, mock_db_user)

    mock_state.set_state.assert_awaited_with(VideoGenFSM.prompt_input)
    updated = await mock_state.get_data()
    assert updated["parent_generation_id"] == 777
    assert updated["source_feed_gen_id"] is None
    assert updated["video_reuse_prompt"] is None
    assert updated["image_url"] == ["https://cdn.test/a.jpg", "https://cdn.test/b.jpg"]
    assert "Новый промпт" in edit_message.await_args.args[1]


@pytest.mark.asyncio
async def test_reparams_video_restores_prompt_and_shows_launch_button() -> None:
    call = make_callback(data="reparams:video:777")
    mock_state = _fake_state()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    prev = SimpleNamespace(
        id=777,
        user_id=42,
        model="gemini-omni-video",
        gen_type=GenerationType.video,
        prompt="same prompt",
        task_id="task_prev",
        source_feed_gen_id=88,
    )
    mock_cost = _make_video_model_cost("gemini-omni-video", 90, "Gemini Omni")
    status_payload = {
        "data": {
            "param": {
                "input": {
                    "duration": "8",
                    "aspect_ratio": "9:16",
                    "resolution": "720p",
                    "image_urls": ["https://cdn.test/a.jpg"],
                }
            }
        }
    }

    with (
        patch("bot.handlers.video_gen.repo", AsyncMock(
            get_generation_by_id=AsyncMock(return_value=prev),
            resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        )),
        patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            kieai_client=SimpleNamespace(get_task_status=AsyncMock(return_value=status_payload)),
        )),
        patch("bot.handlers.video_gen.safe_edit_message", AsyncMock()) as edit_message,
    ):
        await video_gen.cb_reparams_video(call, AsyncMock(), mock_state, mock_db_user, AsyncMock())

    mock_state.set_state.assert_awaited_with(VideoGenFSM.params_select)
    updated = await mock_state.get_data()
    assert updated["video_reuse_prompt"] == "same prompt"
    assert updated["source_feed_gen_id"] == 88
    markup = edit_message.await_args.kwargs["reply_markup"]
    texts = {button.text for row in markup.inline_keyboard for button in row}
    assert "▶️ Запустить" in texts


@pytest.mark.asyncio
async def test_seedance_reparams_opens_content_override_editor() -> None:
    call = make_callback(data="reparams:video:777")
    mock_state = _fake_state()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru")
    prev = SimpleNamespace(
        id=777,
        user_id=42,
        model=video_gen.SEEDANCE25_MODEL_KEY,
        gen_type=GenerationType.video,
        prompt="keep composition",
        task_id="task_prev",
        source_feed_gen_id=None,
        result_url="https://cdn.test/generated-video.mp4",
        input_params={
            "duration": 5,
            "aspect_ratio": "adaptive",
            "resolution": "720p",
            "image_url": "https://cdn.test/ref.jpg",
        },
    )
    mock_cost = _make_video_model_cost(video_gen.SEEDANCE25_MODEL_KEY, 90, "Seedance 2.5")

    with (
        patch("bot.handlers.video_gen.repo", AsyncMock(
            get_generation_by_id=AsyncMock(return_value=prev),
            resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        )),
        patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            kieai_client=SimpleNamespace(get_task_status=AsyncMock(return_value={})),
        )),
        patch("bot.handlers.video_gen.safe_edit_message", AsyncMock()) as edit_message,
    ):
        await video_gen.cb_reparams_video(call, AsyncMock(), mock_state, mock_db_user, AsyncMock())

    mock_state.set_state.assert_awaited_with(VideoGenFSM.seedance_repeat_edit)
    updated = await mock_state.get_data()
    assert updated["seedance_repeat_editor"] is True
    assert updated["video_reuse_prompt"] == "keep composition"
    assert updated["seedance_repeat_source_video_url"] == "https://cdn.test/generated-video.mp4"
    markup = edit_message.await_args.kwargs["reply_markup"]
    texts = {button.text for row in markup.inline_keyboard for button in row}
    assert "🔢 Число / цифры" in texts
    assert "👕 Одежда" in texts
    assert "▶️ Запустить повтор" in texts


def test_seedance_repeat_prompt_assigns_source_video_and_clothing_reference_roles() -> None:
    from core.seedance_repeat_overrides import build_seedance_repeat_prompt

    rendered = build_seedance_repeat_prompt(
        "Keep the original scene and movement.",
        number="25",
        clothing="чёрная кожаная куртка",
        identity_image_count=0,
        clothing_image_index=1,
    )

    assert "@Video1 is the authoritative source video" in rendered
    assert "@Image1 is the clothing and outfit reference only" in rendered
    assert 'exactly "25"' in rendered
    assert "чёрная кожаная куртка" in rendered
    assert "Do not copy the face" in rendered


def test_seedance_repeat_prompt_keeps_identity_refs_before_clothing_ref() -> None:
    from core.seedance_repeat_overrides import build_seedance_repeat_prompt

    rendered = build_seedance_repeat_prompt(
        "Keep her identity.",
        number="",
        clothing="",
        identity_image_count=2,
        clothing_image_index=3,
    )

    assert "@Image1 is the primary identity" in rendered
    assert "@Image2" in rendered
    assert "same person" in rendered
    assert "@Image3 is the clothing and outfit reference only" in rendered
    assert "Replace only the requested attributes" in rendered


def test_seedance_repeat_reference_plan_reuses_identity_refs_and_appends_clothing() -> None:
    from core.seedance_repeat_overrides import build_seedance_repeat_reference_plan

    refs, identity_count, clothing_index, roles = build_seedance_repeat_reference_plan(
        ["https://cdn.test/front.jpg", "https://cdn.test/side.jpg", "https://cdn.test/old-outfit.jpg"],
        stored_roles=["identity_primary", "identity_support", "clothing"],
        legacy_identity_transfer=False,
        clothing_reference_url="https://cdn.test/new-outfit.jpg",
    )

    assert refs == [
        "https://cdn.test/front.jpg",
        "https://cdn.test/side.jpg",
        "https://cdn.test/new-outfit.jpg",
    ]
    assert identity_count == 2
    assert clothing_index == 3
    assert roles == ["identity_primary", "identity_support", "clothing"]


def test_seedance_repeat_reference_plan_recovers_legacy_identity_transfer() -> None:
    from core.seedance_repeat_overrides import build_seedance_repeat_reference_plan

    refs, identity_count, clothing_index, roles = build_seedance_repeat_reference_plan(
        ["https://cdn.test/front.jpg", "https://cdn.test/side.jpg"],
        stored_roles=None,
        legacy_identity_transfer=True,
        clothing_reference_url="https://cdn.test/jacket.jpg",
    )

    assert refs[-1] == "https://cdn.test/jacket.jpg"
    assert identity_count == 2
    assert clothing_index == 3
    assert roles == ["identity_primary", "identity_support", "clothing"]


@pytest.mark.asyncio
async def test_seedance_repeat_launch_sends_role_order_to_provider() -> None:
    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    source_message = make_message(text="repeat")
    source_message.answer = AsyncMock(return_value=status_msg)
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(
        id=42,
        credits=500,
        language="ru",
        username="test",
        full_name="Test",
        is_banned=False,
    )
    mock_state = _fake_state(
        model_key=video_gen.SEEDANCE25_MODEL_KEY,
        duration=5,
        aspect_ratio="adaptive",
        resolution="720p",
        mode="image",
        credits=10,
        grok_mode="multimodal",
        image_url=[
            "https://cdn.test/front.jpg",
            "https://cdn.test/side.jpg",
        ],
        reference_video_url=None,
        audio_ids=[
            "__apix_seedance25:identity_transfer=true",
            "__apix_seedance25:generate_audio=false",
        ],
        seedance_repeat_editor=True,
        seedance_repeat_source_video_url="https://cdn.test/generated-video.mp4",
        seedance_repeat_number="25",
        seedance_repeat_clothing="",
        seedance_repeat_clothing_file_id="tg-clothing",
        seedance_reference_roles=None,
    )
    mock_cost = _make_video_model_cost(video_gen.SEEDANCE25_MODEL_KEY, 10, "Seedance 2.5")
    mock_gen = SimpleNamespace(id=999, task_id=None, model=video_gen.SEEDANCE25_MODEL_KEY)
    repo_stub = AsyncMock(
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        get_generation_by_id=AsyncMock(return_value=None),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )

    with (
        patch("bot.handlers.video_gen.repo", repo_stub),
        patch(
            "bot.handlers.video_gen.mirror_telegram_file",
            AsyncMock(return_value="https://cdn.test/jacket.jpg"),
        ),
        patch(
            "bot.handlers.video_gen.seedance25_edit_billing_duration",
            AsyncMock(return_value=5),
        ),
        patch("bot.handlers.video_gen.measured_video_seconds", AsyncMock(
            return_value=VideoSeconds(output=5, references=0, billable=5, reference_count=0),
        )),
        patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(
                return_value=SimpleNamespace(
                    task_id="task_repeat",
                    provider="kieai",
                    uses_webhook=True,
                )
            ),
            get_poll_fn=MagicMock(),
        )) as mock_video_service,
    ):
        ok = await video_gen._launch_video_generation_from_state(
            source_message=source_message,
            state=mock_state,
            session=mock_session,
            db_user=mock_db_user,
            bot=mock_bot,
            prompt="Keep the original person and scene.",
            parent_generation_id=777,
        )

    assert ok is True
    provider_prompt = mock_video_service.generate_video.await_args.args[1]
    provider_kwargs = mock_video_service.generate_video.await_args.kwargs
    assert "@Video1 is the authoritative source video" in provider_prompt
    assert "@Image1 is the primary identity" in provider_prompt
    assert "@Image2" in provider_prompt
    assert "@Image3 is the clothing and outfit reference only" in provider_prompt
    assert 'exactly "25"' in provider_prompt
    assert provider_kwargs["image_url"] == [
        "https://cdn.test/front.jpg",
        "https://cdn.test/side.jpg",
        "https://cdn.test/jacket.jpg",
    ]
    assert provider_kwargs["reference_video_url"] == "https://cdn.test/generated-video.mp4"
    assert "__apix_seedance25:identity_transfer=true" not in provider_kwargs["audio_ids"]
    input_params = repo_stub.create_generation.await_args.kwargs["input_params"]
    assert input_params["reference_video_url"] == "https://cdn.test/generated-video.mp4"
    assert input_params["seedance_reference_roles"] == [
        "identity_primary",
        "identity_support",
        "clothing",
    ]


@pytest.mark.asyncio
async def test_handle_video_prompt_keeps_reprompt_parent_generation() -> None:
    msg = make_message(text="new prompt")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="kling-3.0/video",
        duration=5,
        aspect_ratio="16:9",
        resolution="1080p",
        mode="text",
        credits=10,
        grok_mode="normal",
        parent_generation_id=777,
    )
    mock_cost = _make_video_model_cost("kling-3.0/video", 10, "Kling 3.0")
    mock_gen = SimpleNamespace(id=778, task_id=None, model="kling-3.0/video")

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )) as mock_repo:
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_abc", provider="kieai", uses_webhook=True)),
            get_poll_fn=MagicMock(),
        )):
            await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    assert mock_repo.create_generation.await_args.kwargs["parent_generation_id"] == 777


# ── _params_summary ───────────────────────────────────────────────────────────

def test_params_summary_with_all_params() -> None:
    data = {"aspect_ratio": "16:9", "duration": 10, "resolution": "1080p", "grok_mode": "turbo"}
    result = video_gen._params_summary(data)
    assert "16:9" in result
    assert "10 сек" in result


def test_params_summary_empty() -> None:
    assert video_gen._params_summary({}) == "по умолчанию"


# ── _has_params ───────────────────────────────────────────────────────────────

def test_has_params_true() -> None:
    assert video_gen._has_params("kling-3.0/video") is True


def test_has_params_true_for_motion() -> None:
    assert video_gen._has_params("kling-2.6/motion-control") is True


def test_has_params_false() -> None:
    assert video_gen._has_params("nonexistent_model") is False


# ── handle_video_prompt ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_handle_video_prompt_insufficient_credits(active_topup_plan) -> None:
    msg = make_message(text="some prompt")
    msg.answer = AsyncMock()
    mock_state = AsyncMock()
    mock_state.get_data = AsyncMock(return_value={"model_key": "kling-3.0/video", "duration": 5, "credits": 10})
    mock_db_user = SimpleNamespace(id=42, credits=3, language="ru")
    with patch("bot.handlers.video_gen.repo", AsyncMock(spend_credits=AsyncMock(return_value=False))):
        await video_gen.handle_video_prompt(msg, mock_state, AsyncMock(), mock_db_user, AsyncMock())
    msg.answer.assert_awaited_once()
    assert "недостаточно" in msg.answer.call_args[0][0].lower()
    markup = msg.answer.await_args.kwargs["reply_markup"]
    assert any(button.callback_data == active_topup_plan for row in markup.inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_handle_video_prompt_generates() -> None:
    msg = make_message(text="a beautiful sunset")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="kling-3.0/video", duration=5,
        aspect_ratio="16:9", resolution="1080p",
        mode="text", credits=10, grok_mode="normal",
    )
    mock_cost = _make_video_model_cost("kling-3.0/video", 10, "Kling 3.0")
    mock_gen = SimpleNamespace(id=100, task_id=None, model="kling-3.0/video")

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )):
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_abc", provider="direct")),
            get_poll_fn=MagicMock(return_value=MagicMock()),
        )):
            with patch("bot.handlers.video_gen.polling", new=SimpleNamespace(poll_until_done=AsyncMock())):
                await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    mock_state.set_state.assert_awaited_once_with(VideoGenFSM.generating)


@pytest.mark.asyncio
async def test_handle_video_prompt_grok_spends_per_second_price() -> None:
    msg = make_message(text="dramatic storm over sea")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=100, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="grok-imagine/text-to-video", duration=6,
        aspect_ratio="16:9", resolution="720p",
        mode="text", credits=45, grok_mode="normal",
    )
    mock_cost = _make_video_model_cost("grok-imagine/text-to-video", 45, "Grok T2V")
    mock_gen = SimpleNamespace(id=101, task_id=None, model="grok-imagine/text-to-video")
    spend_credits = AsyncMock(return_value=True)
    resolve_video_model_cost = AsyncMock(return_value=mock_cost)

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=spend_credits,
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=resolve_video_model_cost,
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )):
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_grok", provider="direct")),
            get_poll_fn=MagicMock(return_value=MagicMock()),
        )):
            with patch("bot.handlers.video_gen.polling", new=SimpleNamespace(poll_until_done=AsyncMock())):
                await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    assert resolve_video_model_cost.await_args.kwargs["resolution"] == "720p"
    assert spend_credits.await_args.args[1:] == (42, 270)


@pytest.mark.asyncio
async def test_handle_video_prompt_preserves_fractional_credit_price() -> None:
    msg = make_message(text="animate portrait")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=100, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="grok-imagine-video-1-5-preview", duration=6,
        aspect_ratio="auto", resolution="480p",
        mode="image", credits=0.6, grok_mode=None,
        image_url="https://example.test/ref.jpg",
    )
    mock_cost = _make_video_model_cost("grok-imagine-video-1-5-preview", 0.6, "Grok 1.5")
    mock_gen = SimpleNamespace(id=102, task_id=None, model="grok-imagine-video-1-5-preview")
    spend_credits = AsyncMock(return_value=True)

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=spend_credits,
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )), patch("bot.handlers.video_gen._video_reference_image_url", AsyncMock(return_value="https://example.test/ref.jpg")), patch(
        "bot.handlers.video_gen.video_service",
        new=SimpleNamespace(
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_grok_15", provider="direct")),
            get_poll_fn=MagicMock(return_value=MagicMock()),
        ),
    ), patch("bot.handlers.video_gen.polling", new=SimpleNamespace(poll_until_done=AsyncMock())):
        await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    assert spend_credits.await_args.args[1:] == (42, 3.6)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,task_id", [
    ("higgsfield", "hf-task-1"),
    ("neironych", "neironych:provider-uuid"),
])
async def test_handle_video_prompt_polls_on_provider_budget(provider, task_id) -> None:
    """Провайдер задачи уходит в poll_until_done, чтобы Genjutsu получил свой таймаут."""
    msg = make_message(text="animate this scene")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="kling-3.0/video", duration=5,
        aspect_ratio="16:9", resolution="1080p",
        mode="text", credits=10, grok_mode="normal",
    )
    mock_cost = _make_video_model_cost("kling-3.0/video", 10, "Kling 3.0")
    mock_gen = SimpleNamespace(id=103, task_id=None, model="kling-3.0/video")
    poll_until_done = AsyncMock()

    with patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
        get_generation_by_id=AsyncMock(return_value=SimpleNamespace(status="processing")),
        finish_generation=AsyncMock(return_value=True),
        fail_generation_and_refund=AsyncMock(return_value=(True, 10)),
    )):
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(
                return_value=SimpleNamespace(task_id=task_id, provider=provider),
            ),
            get_poll_fn=MagicMock(return_value=MagicMock()),
        )):
            with patch("bot.handlers.video_gen.polling", new=SimpleNamespace(
                poll_until_done=poll_until_done,
            )):
                await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)
                await asyncio.sleep(0.05)
                if provider == "neironych":
                    # Seedance completes through the durable scheduler/outbox,
                    # not the foreground task whose timeout would refund it.
                    poll_until_done.assert_not_awaited()
                else:
                    context = AsyncMock()
                    context.__aenter__.return_value = mock_session
                    with (
                        patch("bot.handlers.video_gen.AsyncSessionLocal", return_value=context),
                        patch("bot.handlers.video_gen._send_video_with_fallback", AsyncMock()) as deliver,
                    ):
                        await poll_until_done.await_args.args[2]("https://cdn.test/video.mp4")
                        assert f"<code>{task_id.removeprefix('neironych:')}</code>" in deliver.await_args.kwargs["caption"]
                        await poll_until_done.await_args.args[3]("Provider failed")
                        assert f"<code>{task_id.removeprefix('neironych:')}</code>" in msg.answer.return_value.edit_text.await_args.args[0]

    if provider == "neironych":
        poll_until_done.assert_not_awaited()
    else:
        assert poll_until_done.await_args.args[0] == task_id
        assert poll_until_done.await_args.kwargs["provider"] == provider

    acknowledgment = msg.answer.return_value.edit_text.await_args_list[0].args[0]
    assert f"<code>{task_id.removeprefix('neironych:')}</code>" in acknowledgment
    assert "neironych:" not in acknowledgment


def test_video_state_resolution_normalizes_kling_motion_aliases() -> None:
    assert video_gen._normalize_resolution_for_state("kling-3.0/video", "2K") == "pro"
    assert video_gen._normalize_resolution_for_state("kling-3.0/video", "720p") == "std"
    assert video_gen._normalize_resolution_for_state("kling-3.0/motion-control", "pro") == "1080p"


@pytest.mark.asyncio
async def test_handle_video_prompt_motion_control_keeps_user_prompt() -> None:
    msg = make_message(text="camera push in")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="kling-2.6/motion-control",
        duration=5,
        resolution="720p",
        mode="motion",
        credits=7,
        motion_step="prompt",
        image_url="https://example.test/person.jpg",
        reference_video_url="https://example.test/ref.mp4",
    )
    mock_cost = _make_video_model_cost("kling-2.6/motion-control", 7, "Kling 2.6 Motion")
    mock_gen = SimpleNamespace(id=101, task_id=None, model="kling-2.6/motion-control")

    with patch("bot.handlers.video_gen.measured_video_seconds", AsyncMock(
        return_value=VideoSeconds(output=5, references=0, billable=5, reference_count=0),
    )), patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )) as mock_repo:
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_motion", provider="kieai")),
            get_poll_fn=MagicMock(),
        )) as mock_video_service:
            await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    assert mock_repo.create_generation.await_args.args[4] == "camera push in"
    assert mock_video_service.generate_video.await_args.args[1] == "camera push in"


@pytest.mark.asyncio
async def test_handle_video_prompt_passes_gemini_omni_extras() -> None:
    msg = make_message(text="multimodal video")
    msg.answer = AsyncMock()
    mock_session = AsyncMock()
    mock_bot = AsyncMock()
    mock_db_user = SimpleNamespace(id=42, credits=500, language="ru", username="test", full_name="Test", is_banned=False)
    mock_state = _fake_state(
        model_key="gemini-omni-video",
        duration=4,
        aspect_ratio="16:9",
        resolution="720p",
        mode="video",
        credits=240,
        grok_mode="normal",
        reference_video_url="https://cdn.test/source.mp4",
        video_clip_start=0,
        video_clip_end=8,
        audio_ids=["audio_1"],
        character_ids=["character_1"],
        seed=99,
    )
    mock_cost = _make_video_model_cost("gemini-omni-video", 240, "Gemini Omni")
    mock_gen = SimpleNamespace(id=102, task_id=None, model="gemini-omni-video")

    with patch("bot.handlers.video_gen.measured_video_seconds", AsyncMock(
        return_value=VideoSeconds(output=4, references=0, billable=4, reference_count=0),
    )), patch("bot.handlers.video_gen.repo", AsyncMock(
        spend_credits=AsyncMock(return_value=True),
        create_generation=AsyncMock(return_value=mock_gen),
        update_generation_task=AsyncMock(),
        resolve_video_model_cost=AsyncMock(return_value=mock_cost),
        fail_generation=AsyncMock(),
        add_credits=AsyncMock(),
    )):
        with patch("bot.handlers.video_gen.video_service", new=SimpleNamespace(
            generate_video=AsyncMock(return_value=SimpleNamespace(task_id="task_omni", provider="kieai")),
            get_poll_fn=MagicMock(),
        )) as mock_video_service:
            await video_gen.handle_video_prompt(msg, mock_state, mock_session, mock_db_user, mock_bot)

    kwargs = mock_video_service.generate_video.await_args.kwargs
    assert kwargs["reference_video_url"] == "https://cdn.test/source.mp4"
    assert kwargs["audio_ids"] == ["audio_1"]
    assert kwargs["character_ids"] == ["character_1"]
    assert kwargs["video_end"] == 8
    assert kwargs["seed"] == 99

@pytest.mark.asyncio
async def test_wan30_initial_telegram_selection_defaults_to_5sec_720p(monkeypatch):
    call = make_callback(data="vid_model:wan/3-0-video")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    state = _fake_state()
    model_cost = _make_video_model_cost("wan/3-0-video", 12, "Wan 3.0")
    resolve = AsyncMock(return_value=model_cost)
    monkeypatch.setattr(video_gen, "_resolve_video_model_cost", resolve)
    await video_gen.cb_video_model(call, AsyncMock(), state,
        SimpleNamespace(id=42, credits=1000, language="ru"))
    assert resolve.await_args.kwargs["duration"] == 5
    assert resolve.await_args.kwargs["resolution"] == "720p"
    data = await state.get_data()
    assert data["aspect_ratio"] == "adaptive"
    assert data["resolution"] == "720p"
    assert data["duration"] == 5

@pytest.mark.asyncio
async def test_wan30_telegram_low_balance_can_still_choose_cheaper_quality(monkeypatch):
    call = make_callback(data="vid_model:wan/3-0-video")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    state = _fake_state()
    model_cost = _make_video_model_cost("wan/3-0-video", 12, "Wan 3.0")
    monkeypatch.setattr(video_gen, "_resolve_video_model_cost", AsyncMock(return_value=model_cost))
    await video_gen.cb_video_model(call, AsyncMock(), state,
        SimpleNamespace(id=42, credits=35, language="ru"))
    assert state.set_state.await_args.args[0] == VideoGenFSM.mode_select


@pytest.mark.asyncio
async def test_wan_repeat_restores_persisted_multimedia_without_fetching_supplier(monkeypatch):
    import json

    from api.wan30_contract import Wan30Request
    from api.wan30_launch import Wan30Quote

    request = Wan30Request(
        model="wan/3-0-video", prompt="Replace background", mode="edit",
        duration=7, resolution="1080p", aspect_ratio="adaptive",
        audio=False, nsfw_checker=False, seed=0,
        reference_image_urls=("https://test.example.com/face.png",),
        reference_video_urls=(
            "https://test.example.com/main.mp4",
            "https://test.example.com/motion.mp4",
        ),
        reference_video_durations=(3.5, 4.5),
        reference_audio_urls=("https://test.example.com/music.mp3",),
        reference_audio_durations=(4,),
    )
    saved = Wan30Quote(
        request=request, billable_seconds=15, rate=24, credits=360, resolution="1080p",
    ).stored_params()
    prev = SimpleNamespace(
        model=request.model, input_params=json.dumps(saved),
        task_id="kie-paid-previous", parent_generation_id=None,
    )
    no_supplier_get = AsyncMock(side_effect=AssertionError("repeat uses stored validated inputs"))
    monkeypatch.setattr(video_gen.video_service.kieai_client, "get_task_status", no_supplier_get)
    params = await video_gen._video_repeat_params_for_generation(AsyncMock(), prev)
    state = video_gen._video_state_from_repeat_params(request.model, params)
    assert state["mode"] == "video"
    assert state["reference_video_url"] == "https://test.example.com/main.mp4"
    assert state["wan_reference_video_urls"] == ["https://test.example.com/motion.mp4"]
    assert state["wan_reference_audio_urls"] == ["https://test.example.com/music.mp3"]
    assert state["wan_audio"] is False
    assert state["wan_nsfw_checker"] is False
    assert state["seed"] == 0
    assert state["image_url"] == ["https://test.example.com/face.png"]
    no_supplier_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_wan_repeat_first_last_frames_survive_restore(monkeypatch):
    import json

    from api.wan30_contract import Wan30Request
    from api.wan30_launch import Wan30Quote

    req = Wan30Request(
        model="wan/3-0-video-prime", prompt="Slow crane shot", mode="first_last",
        first_frame_url="https://test.example.com/first.png",
        last_frame_url="https://test.example.com/last.png",
    )
    prev = SimpleNamespace(
        model=req.model, task_id="kie-previous", parent_generation_id=None,
        input_params=json.dumps(Wan30Quote(
            request=req, billable_seconds=5, rate=18, credits=90, resolution="720p",
        ).stored_params()),
    )
    monkeypatch.setattr(video_gen.video_service.kieai_client, "get_task_status",
                        AsyncMock(side_effect=AssertionError("no supplier GET")))
    state = video_gen._video_state_from_repeat_params(
        req.model, await video_gen._video_repeat_params_for_generation(AsyncMock(), prev),
    )
    assert state["mode"] == "image"
    assert state["wan_first_frame_url"] == req.first_frame_url
    assert state["wan_last_frame_url"] == req.last_frame_url


def test_wan_bot_advanced_controls_are_collapsed_but_complete_when_open():
    base = {
        "model_key": "wan/3-0-video", "mode": "video", "duration": 5,
        "resolution": "720p", "aspect_ratio": "adaptive", "wan_audio": True,
    }
    def actions(data):
        keyboard = video_gen._video_params_reply_markup(data["model_key"], data)
        return {
            button.callback_data for row in keyboard.inline_keyboard
            for button in row if button.callback_data
        }
    collapsed = actions(base)
    assert "vpar_wan_advanced" in collapsed
    assert "vpar_wan_nsfw" not in collapsed
    expanded = actions({**base, "wan_advanced_open": True})
    assert {
        "vpar_wan_advanced", "vpar_wan_nsfw",
        "vpar_wan_input:seed", "vpar_wan_input:first",
        "vpar_wan_input:last", "vpar_wan_input:video",
        "vpar_wan_input:audio", "vpar_wan_input:file",
        "vpar_wan_input:link", "vpar_wan_input:photo",
    } <= expanded


def test_wan_advanced_text_validation_and_clear():
    from api.wan30_contract import WAN30_MODELS
    assert "wan/3-0-video-prime" in WAN30_MODELS
    assert video_gen._wan_advanced_updates("seed", "0", {"mode": "text"}) == {"seed": 0}
    assert video_gen._wan_advanced_updates("seed", "-", {"mode": "text"}) == {"seed": None}
    assert video_gen._wan_advanced_updates("audio", "-", {"mode": "text"}) == {
        "wan_reference_audio_urls": [],
    }
    assert video_gen._wan_advanced_updates(
        "video",
        "https://apixbotai.com/static/upload/one.mp4\nhttps://apixbotai.com/static/upload/one.mp4",
        {"mode": "video"},
    ) == {"wan_reference_video_urls": ["https://apixbotai.com/static/upload/one.mp4"]}
    with pytest.raises(ValueError):
        video_gen._wan_advanced_updates("video", "http://localhost/private", {"mode": "video"})
    with pytest.raises(ValueError):
        video_gen._wan_advanced_updates("first", "https://example.test/image.png", {"mode": "text"})


@pytest.mark.asyncio
async def test_wan_advanced_menu_toggles_without_leaving_params():
    state = _fake_state(model_key="wan/3-0-video", mode="video", duration=5,
                        resolution="720p", aspect_ratio="adaptive")
    call = make_callback(data="vpar_wan_advanced")
    call.message.edit_reply_markup = AsyncMock()
    await video_gen.cb_wan_advanced_menu(call, state)
    assert (await state.get_data())["wan_advanced_open"] is True
    assert state.set_state.await_count == 0
    call.message.edit_reply_markup.assert_awaited_once()


@pytest.mark.asyncio
async def test_wan_advanced_input_prompt_and_clear_roundtrip():
    state = _fake_state(
        model_key="wan/3-0-video", mode="video",
        duration=5, resolution="720p", aspect_ratio="adaptive",
        wan_advanced_open=True,
    )
    call = make_callback(data="vpar_wan_input:seed")
    await video_gen.cb_wan_advanced_input(call, state)
    assert state.set_state.await_args.args == (VideoGenFSM.omni_ids_input,)
    assert (await state.get_data())["wan_input_target"] == "seed"
    message = make_message(text="0")
    await video_gen.handle_omni_ids_input(message, state, AsyncMock())
    assert (await state.get_data())["seed"] == 0
    assert (await state.get_data())["wan_input_target"] is None
    assert state.set_state.await_args.args == (VideoGenFSM.params_select,)
    assert "Seed" in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_wan_advanced_safety_toggle():
    state = _fake_state(model_key="wan/3-0-video", mode="text", duration=5,
                        resolution="720p", aspect_ratio="adaptive",
                        wan_advanced_open=True, wan_nsfw_checker=True)
    call = make_callback(data="vpar_wan_nsfw")
    call.message.edit_reply_markup = AsyncMock()
    await video_gen.cb_wan_advanced_safety(call, state)
    assert (await state.get_data())["wan_nsfw_checker"] is False
    call.message.edit_reply_markup.assert_awaited_once()


@pytest.mark.asyncio
async def test_wan_advanced_photo_upload_returns_to_price_controls(monkeypatch):
    state = _fake_state(model_key="wan/3-0-video", mode="video",
                        resolution="720p", wan_input_target="photo",
                        wan_advanced_open=True)
    msg = make_message()
    msg.photo = [SimpleNamespace(file_id="tg_photo123", file_size=700)]
    bot = AsyncMock()
    mirrored = AsyncMock(return_value="https://apixbotai.com/static/upload/ref.png")
    monkeypatch.setattr(video_gen, "mirror_telegram_file", mirrored)
    await video_gen.handle_wan_advanced_media_upload(msg, state, bot)
    assert (await state.get_data())["wan_reference_image_urls"] == [
        "https://apixbotai.com/static/upload/ref.png"
    ]
    assert (await state.get_data())["wan_input_target"] is None
    assert state.set_state.await_args.args == (VideoGenFSM.params_select,)
    mirrored.assert_awaited_once_with(bot, "tg_photo123", is_video=False)
    msg.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_wan_advanced_video_upload_is_server_measured(monkeypatch):
    from api import wan30_launch
    from api.media_gateway import MediaKind

    state = _fake_state(model_key="wan/3-0-video", mode="video",
                        resolution="720p", wan_input_target="video",
                        wan_advanced_open=True)
    msg = make_message()
    msg.video = SimpleNamespace(file_id="tg_clip", file_size=1500)
    bot = AsyncMock()
    url = "https://apixbotai.com/static/upload/extra.mp4"
    mirror = AsyncMock(return_value=url)
    probe = AsyncMock(return_value=6.5)
    monkeypatch.setattr(video_gen, "mirror_telegram_file", mirror)
    monkeypatch.setattr(wan30_launch, "_duration_for_owned_media", probe)
    await video_gen.handle_wan_advanced_media_upload(msg, state, bot)
    assert (await state.get_data())["wan_reference_video_urls"] == [url]
    probe.assert_awaited_once_with(url, MediaKind.VIDEO)
    assert (await state.get_data())["wan_input_target"] is None
    assert state.set_state.await_args.args == (VideoGenFSM.params_select,)


@pytest.mark.asyncio
async def test_wan_advanced_audio_upload_is_owned_and_verified(monkeypatch):
    from io import BytesIO

    from api import wan30_launch
    from api.media_gateway import MediaKind

    state = _fake_state(model_key="wan/3-0-video", mode="video",
                        resolution="720p", wan_input_target="audio",
                        wan_advanced_open=True)
    msg = make_message()
    msg.audio = SimpleNamespace(file_id="tg_audio", mime_type="audio/mpeg", file_size=6)
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="voice.mp3")
    bot.download_file.return_value = BytesIO(b"record")
    uploaded = "https://apixbotai.com/static/upload/mpeg.mp3"
    save = MagicMock(return_value=uploaded)
    probe = AsyncMock(return_value=3.0)
    monkeypatch.setattr(video_gen, "save_public_file", save)
    monkeypatch.setattr(wan30_launch, "_duration_for_owned_media", probe)
    await video_gen.handle_wan_advanced_media_upload(msg, state, bot)
    save.assert_called_once_with(b"record", content_type="audio/mpeg")
    probe.assert_awaited_once_with(uploaded, MediaKind.AUDIO)
    assert (await state.get_data())["wan_reference_audio_urls"] == [uploaded]
    assert state.set_state.await_args.args == (VideoGenFSM.params_select,)


@pytest.mark.asyncio
async def test_wan_advanced_document_upload_uses_content_hash_not_original_filename(
    monkeypatch, tmp_path,
):
    from io import BytesIO

    state = _fake_state(model_key="wan/3-0-video", mode="text",
                        wan_input_target="file", wan_advanced_open=True)
    msg = make_message()
    msg.document = SimpleNamespace(
        file_id="tg_attachment", file_name="../user secrets.pdf",
        mime_type="application/pdf", file_size=15,
    )
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="document.pdf")
    bot.download_file.return_value = BytesIO(b"PDF SAFE")
    monkeypatch.setattr(video_gen, "get_static_upload_directory", lambda: tmp_path)
    monkeypatch.setattr(video_gen, "public_upload_url",
                        lambda name: f"https://apixbotai.com/static/upload/{name}")
    await video_gen.handle_wan_advanced_media_upload(msg, state, bot)
    urls = (await state.get_data())["wan_reference_file_urls"]
    assert len(urls) == 1
    assert urls[0].endswith(".pdf")
    assert ".." not in urls[0] and "secrets" not in urls[0]
    assert list((tmp_path / "wan-inputs").glob("*.pdf"))


@pytest.mark.asyncio
async def test_wan_advanced_rejects_unsupported_audio_and_stays_in_input_state(monkeypatch):
    state = _fake_state(model_key="wan/3-0-video", mode="video",
                        wan_input_target="audio", wan_advanced_open=True)
    msg = make_message()
    msg.document = SimpleNamespace(file_id="evil", mime_type="application/x-executable",
                                   file_name="evil.exe", file_size=12)
    bot = AsyncMock()
    await video_gen.handle_wan_advanced_media_upload(msg, state, bot)
    bot.download_file.assert_not_awaited()
    assert (await state.get_data())["wan_input_target"] == "audio"
    state.set_state.assert_not_awaited()
    assert "❌" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["wan/3-0-video", "wan/3-0-video-prime"])
async def test_wan_feed_video_collects_four_photos_before_done(model):
    state = _fake_state(model_key=model, mode="video", feed_force_reference=True,
                        feed_use_gen_type="video", feed_use_prompt="hidden recipe",
                        feed_use_required_photos=4, ref_file_ids=[], resolution="720p", duration=5)
    with patch.object(video_gen.repo, "get_model_cost", AsyncMock(return_value=_make_video_model_cost(model))):
        for i in range(4):
            msg = make_message(text="")
            msg.photo = [SimpleNamespace(file_size=1000, file_id=f"reader-{i}")]
            msg.answer = AsyncMock()
            await video_gen.handle_image_upload(msg, state, AsyncMock())
    data = await state.get_data()
    assert data["ref_file_ids"] == ["reader-0", "reader-1", "reader-2", "reader-3"]
    assert video_gen._video_ref_count(data) == 4
    assert not state.set_state.called
    call = make_callback(data="ref:done_multi")
    with patch.object(video_gen.repo, "get_model_cost", AsyncMock(return_value=_make_video_model_cost(model))):
        await video_gen.cb_video_ref_done_multi(call, state, AsyncMock())
    state.set_state.assert_awaited_once_with(VideoGenFSM.params_select)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["image", "video"])
async def test_wan_feed_done_requires_recipe_photo_count(mode):
    state = _fake_state(model_key="wan/3-0-video", mode=mode, feed_use_gen_type="video",
                        feed_use_prompt="hidden recipe", feed_use_required_photos=4,
                        ref_file_ids=["reader-0"])
    call = make_callback(data="ref:done_multi")
    with patch.object(video_gen.repo, "get_model_cost", AsyncMock(return_value=_make_video_model_cost())):
        await video_gen.cb_video_ref_done_multi(call, state, AsyncMock())
    assert not state.set_state.called
    assert "4" in call.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_wan30_prime_new_telegram_draft_uses_native_fixed_ratio(monkeypatch):
    call = make_callback(data="vid_model:wan/3-0-video-prime")
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    state = _fake_state()
    model_cost = _make_video_model_cost("wan/3-0-video-prime", 18, "Wan 3.0 Prime")
    monkeypatch.setattr(video_gen, "_resolve_video_model_cost", AsyncMock(return_value=model_cost))
    await video_gen.cb_video_model(call, AsyncMock(), state,
        SimpleNamespace(id=42, credits=1000, language="ru"))
    data = await state.get_data()
    assert data["aspect_ratio"] == "16:9"
    assert data["duration"] == 5
    assert data["resolution"] == "720p"

@pytest.mark.asyncio
async def test_feed_repeat_asks_for_personalization_before_launch(monkeypatch):
    state = _fake_state(model_key="bytedance/seedance-2-5", feed_use_gen_type="video",
        feed_use_prompt="private creator", feed_use_gen_id=77, duration=10, resolution="720p")
    launch = AsyncMock()
    edit = AsyncMock()
    monkeypatch.setattr(video_gen, "_resolve_video_model_cost", AsyncMock(return_value=_make_video_model_cost()))
    monkeypatch.setattr(video_gen, "_launch_video_generation_from_state", launch)
    monkeypatch.setattr(video_gen, "safe_edit_message", edit)
    await video_gen.cb_vpar_next(make_callback(data="vpar_next"), state, AsyncMock(), SimpleNamespace(id=42), AsyncMock())
    launch.assert_not_awaited()
    state.set_state.assert_awaited_with(VideoGenFSM.feed_repeat_edit)
    assert "Одежда, причёска и цифры" in edit.await_args.args[1]
    assert "private creator" not in edit.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Белый костюм, каре, число 35", "-", "x" * 801])
async def test_native_feed_repeat_collects_changes_before_price_confirmation(monkeypatch, text):
    state = _fake_state(model_key="bytedance/seedance-2-5", feed_use_gen_type="video",
        feed_use_prompt="private creator", feed_use_gen_id=77)
    message = AsyncMock(text=text)
    launch = AsyncMock()
    monkeypatch.setattr(video_gen, "_launch_video_generation_from_state", launch)
    await video_gen.handle_feed_repeat_edit(message, state, AsyncMock(), SimpleNamespace(id=42), AsyncMock())
    if len(text) > 800:
        launch.assert_not_awaited()
        return
    assert (await state.get_data())["feed_use_change_request"] == ("" if text == "-" else text)
    assert launch.await_args.kwargs["prompt"] == "private creator"
    assert launch.await_args.kwargs["source_feed_gen_id"] == 77
    assert launch.await_args.kwargs["hidden_feed_prompt"] is True
