from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api import neironych_seedance_runtime, video_runtime_fixes
from api import seedance25_adapter as s25
from api import seedance25_product_surface as s25_surface
from bot.handlers import seedance25_references as s25_refs
from core.config import settings


@pytest.mark.asyncio
async def test_kie_does_not_create_task_if_audio_delivery_loses_a_track(monkeypatch):
    create_task = AsyncMock(return_value={"data": {"taskId": "paid-task"}})
    service = SimpleNamespace(
        _prepare_video_reference_urls=AsyncMock(return_value=[]),
        _upload_local_media=AsyncMock(side_effect=["https://kie.example/first.mp3", None]),
        kieai_client=SimpleNamespace(create_task=create_task),
        VideoResult=SimpleNamespace,
    )
    monkeypatch.setattr(settings, "SEEDANCE_PRIMARY_PROVIDER", "kieai")
    with pytest.raises(ValueError, match="аудио"):
        await video_runtime_fixes._seedance_generate(
            service, "A dancer follows the tracks", (), {
                "audio_ids": ["https://example.test/first.mp3", "https://example.test/second.mp3"],
            },
        )
    create_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_neironych_audio_only_upload_uses_provider_media_url(tmp_path, monkeypatch):
    track = tmp_path / "source.wav"
    track.write_bytes(b"wave fixture")
    audio_id = "seedance-audio:" + "b" * 48 + ".wav"
    media_url = "https://provider.example/audio.wav"
    client = SimpleNamespace(
        upload_media=AsyncMock(return_value=media_url),
        create_video=AsyncMock(return_value="provider-task"),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(neironych_seedance_runtime, "_client", lambda: client)
    task = await neironych_seedance_runtime.generate_product_video(
        product_model=s25.MODEL_KEY, prompt="Use @Audio 1",
        audio_urls=[audio_id], audio_uploads={audio_id: track}, generate_audio=False,
    )
    assert task == "provider-task"
    client.upload_media.assert_awaited_once_with(
        model="seedance-2.5", media_type="audio", content=b"wave fixture", content_type="audio/wav",
    )
    payload = client.create_video.await_args.kwargs["payload"]
    assert payload["reference_audios"] == [{"url": media_url}]
    assert payload["omni_reference_task_type"] == "reference"
    assert payload["generate_audio"] is False
    assert not {"first_frame_url", "start_image", "end_image"} & payload.keys()


@pytest.mark.asyncio
async def test_kie_fallback_reuploads_private_audio_and_keeps_reference_mode(tmp_path, monkeypatch):
    track = tmp_path / "source.wav"
    track.write_bytes(b"wave fixture")
    audio_id = "seedance-audio:" + "b" * 48 + ".wav"
    remote = "https://kie.example/media.wav"
    prepare = AsyncMock(return_value={audio_id: track})
    monkeypatch.setattr(video_runtime_fixes, "validate_audio_references", prepare)
    monkeypatch.setattr(settings, "SEEDANCE_PRIMARY_PROVIDER", "neironych")
    primary = AsyncMock(side_effect=RuntimeError("confirmed rejection"))
    monkeypatch.setattr(neironych_seedance_runtime, "generate_product_video", primary)
    upload = AsyncMock(return_value=remote)
    create = AsyncMock(return_value={"data": {"taskId": "kie-task"}})
    service = SimpleNamespace(
        _prepare_video_reference_urls=AsyncMock(return_value=[]),
        kieai_client=SimpleNamespace(upload_file_stream=upload, create_task=create),
        VideoResult=SimpleNamespace,
    )
    result = await video_runtime_fixes._seedance_generate(
        service, "Use @Audio 1", (), {"audio_ids": [audio_id], "seedance_audio_owner_id": 123},
    )
    assert result.provider == "kieai"
    prepare.assert_awaited_once_with([audio_id], owner_id=123)
    assert primary.await_args.kwargs["audio_uploads"] == {audio_id: track}
    upload.assert_awaited_once_with(
        b"wave fixture", filename="reference.wav", content_type="audio/wav", upload_path="audio/apix-video-refs",
    )
    payload = create.await_args.args[0]["input"]
    assert payload["reference_audio_urls"] == [remote]
    assert payload["omni_reference_task_type"] == "reference"
    assert not {"reference_audios", "first_frame_url", "last_frame_url"} & payload.keys()


@pytest.mark.asyncio
async def test_telegram_draft_removes_one_audio_and_retains_other_materials(monkeypatch):
    data = {"audio_ids": ["one", "two"], "reference_video_url": ["video"], "ref_file_ids": ["photo"]}
    state = SimpleNamespace(get_data=AsyncMock(return_value=data), update_data=AsyncMock())
    call = SimpleNamespace(data=f"s25ref:audio_remove:{s25_refs._audio_remove_key('one')}", message=SimpleNamespace())
    monkeypatch.setattr(s25_refs, "safe_edit_message", AsyncMock())
    monkeypatch.setattr(s25_refs, "safe_answer_callback", AsyncMock())
    await s25_refs.remove_seedance25_audio(call, state)
    state.update_data.assert_awaited_once_with(audio_ids=["two"])


@pytest.mark.parametrize(
    ("images", "videos", "audios", "expected"),
    [
        ([], [], [], "text"),
        (["one.jpg"], [], [], "multimodal"),
        (["one.jpg", "two.jpg"], [], [], "multimodal"),
        (["one.jpg"], ["motion.mp4"], [], "multimodal"),
        (["one.jpg"], [], ["sound.wav"], "multimodal"),
        ([], ["motion.mp4"], [], "multimodal"),
        ([], [], ["sound.wav"], "multimodal"),
    ],
)
def test_route_is_derived_only_from_actual_references(images, videos, audios, expected) -> None:
    assert s25.route_for_inputs(images=images, videos=videos, audios=audios) == expected


def test_one_photo_is_multimodal_reference_and_keeps_requested_ratio() -> None:
    payload = s25._seedance25_params(
        {
            "reference_image_urls": ["https://example.test/first.jpg"],
            "aspect_ratio": "16:9",
            "duration": 5,
            "resolution": "720p",
        }
    )
    assert payload["reference_image_urls"] == ["https://example.test/first.jpg"]
    assert payload["aspect_ratio"] == "16:9"
    assert "first_frame_url" not in payload
    assert "last_frame_url" not in payload


def test_two_photos_are_multimodal_refs_not_first_last_frames() -> None:
    payload = s25._seedance25_params(
        {
            "reference_image_urls": [
                "https://example.test/a.jpg",
                "https://example.test/b.jpg",
            ],
            "aspect_ratio": "9:16",
            "duration": 10,
            "resolution": "720p",
        }
    )
    assert payload["reference_image_urls"] == [
        "https://example.test/a.jpg",
        "https://example.test/b.jpg",
    ]
    assert payload["aspect_ratio"] == "9:16"
    assert "first_frame_url" not in payload
    assert "last_frame_url" not in payload


def test_video_or_audio_forces_multimodal_reference_payload() -> None:
    payload = s25._seedance25_params(
        {
            "reference_image_urls": ["https://example.test/a.jpg"],
            "reference_video_urls": ["https://example.test/motion.mp4"],
            "reference_audio_urls": ["https://example.test/voice.wav"],
            "duration": 15,
            "resolution": "480p",
        }
    )
    assert payload["reference_image_urls"] == ["https://example.test/a.jpg"]
    assert payload["reference_video_urls"] == ["https://example.test/motion.mp4"]
    assert payload["reference_audio_urls"] == ["https://example.test/voice.wav"]
    assert "first_frame_url" not in payload
    assert "last_frame_url" not in payload


def test_legacy_first_last_fields_are_collapsed_into_multimodal_refs() -> None:
    payload = s25._seedance25_params(
        {
            "first_frame_url": "https://example.test/first.jpg",
            "last_frame_url": "https://example.test/last.jpg",
        }
    )
    assert payload["reference_image_urls"] == [
        "https://example.test/first.jpg",
        "https://example.test/last.jpg",
    ]
    assert "first_frame_url" not in payload
    assert "last_frame_url" not in payload


def test_ui_scenario_control_is_ignored() -> None:
    audio_refs, video_refs, options = s25._control_payload(
        [
            f"{s25.CONTROL_PREFIX}scenario=first_last",
            f"{s25.CONTROL_PREFIX}video_ref=https://example.test/motion.mp4",
            "https://example.test/voice.wav",
        ]
    )
    assert audio_refs == ["https://example.test/voice.wav"]
    assert video_refs == ["https://example.test/motion.mp4"]
    assert "mode" not in options


def test_feed_repeat_seedance25_hides_text_only_escape_hatch() -> None:
    markup = s25_refs._kb(require_image_reference=True)
    callbacks = [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert "s25ref:none" not in callbacks
    assert "s25ref:done" in callbacks


@pytest.mark.asyncio
async def test_feed_repeat_seedance25_cannot_continue_without_photo_reference() -> None:
    call = SimpleNamespace(message=SimpleNamespace(), answer=AsyncMock())
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={
        "feed_force_reference": True,
        "ref_file_ids": [],
        "reference_video_url": [],
        "audio_ids": [],
    })

    await s25_refs._go_params(call, state)

    state.set_state.assert_not_awaited()
    state.update_data.assert_not_awaited()
    call.answer.assert_awaited_once()
    assert call.answer.await_args.kwargs["show_alert"] is True
    assert "фото-референс" in call.answer.await_args.args[0]


class _FakeHTTPException(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _routes():
    def normalize_urls(*values):
        return [str(value) for value in values if str(value or "").strip()]

    def original(**kwargs):
        return kwargs

    return SimpleNamespace(
        _normalize_video_request=original,
        _normalize_public_urls=normalize_urls,
        HTTPException=_FakeHTTPException,
        VIDEO_CAPS={},
        _VIDEO_MODEL_ORDER=[],
    )


def _normalize(routes, **changes):
    body = dict(
        model_key=s25.MODEL_KEY,
        mode="first_last",
        duration=5,
        aspect_ratio="16:9",
        resolution="720p",
        image_url=None,
        reference_urls=[],
        video_url=None,
        video_start=None,
        video_end=None,
        audio_ids=[],
        character_ids=[],
        seed=None,
        grok_mode=None,
    )
    body.update(changes)
    return routes._normalize_video_request(**body)


def test_miniapp_normalizer_ignores_manual_mode_and_routes_from_media(monkeypatch) -> None:
    routes = _routes()
    monkeypatch.setattr(s25, "install_seedance25_provider_support", lambda: None)
    s25.install_seedance25_miniapp(routes)

    text = _normalize(routes)
    assert text["mode"] == "text"

    one = _normalize(routes, image_url="https://example.test/one.jpg")
    assert one["mode"] == "multimodal"
    assert one["image_url"] == ["https://example.test/one.jpg"]
    assert one["aspect_ratio"] == "16:9"

    two = _normalize(
        routes,
        image_url="https://example.test/one.jpg",
        reference_urls=["https://example.test/two.jpg"],
    )
    assert two["mode"] == "multimodal"
    assert two["image_url"] == [
        "https://example.test/one.jpg",
        "https://example.test/two.jpg",
    ]

    mixed = _normalize(
        routes,
        image_url="https://example.test/one.jpg",
        video_url="https://example.test/motion.mp4",
        audio_ids=["https://example.test/voice.wav"],
    )
    assert mixed["mode"] == "multimodal"
    assert mixed["reference_video_url"] == ["https://example.test/motion.mp4"]
    assert mixed["audio_ids"] == ["https://example.test/voice.wav"]


def test_telegram_product_surface_restores_seedance25_in_public_video_groups(monkeypatch) -> None:
    from bot.keyboards import models as keyboard_models

    def key_value(item) -> str:
        return str(getattr(item, "value", item))

    clean_order = [item for item in keyboard_models._VIDEO_MODEL_ORDER if key_value(item) != s25.MODEL_KEY]
    clean_groups = [
        (name, [item for item in keys if key_value(item) != s25.MODEL_KEY])
        for name, keys in keyboard_models._VIDEO_GROUPS
    ]
    monkeypatch.setattr(keyboard_models, "_VIDEO_MODEL_ORDER", clean_order)
    monkeypatch.setattr(keyboard_models, "_VIDEO_GROUPS", clean_groups)
    monkeypatch.setattr(keyboard_models, "VIDEO_CAPS", dict(keyboard_models.VIDEO_CAPS))
    monkeypatch.setattr(keyboard_models, "VIDEO_MODEL_DESC", dict(keyboard_models.VIDEO_MODEL_DESC))

    s25_surface.install_seedance25_product_surface()
    s25_surface.install_seedance25_product_surface()  # startup hooks may run more than once

    order = [key_value(item) for item in keyboard_models._VIDEO_MODEL_ORDER]
    groups = {
        name: [key_value(item) for item in keys]
        for name, keys in keyboard_models._VIDEO_GROUPS
    }

    assert s25.MODEL_KEY in keyboard_models.VIDEO_CAPS
    assert s25.MODEL_KEY in keyboard_models.VIDEO_MODEL_DESC
    assert order.count(s25.MODEL_KEY) == 1
    assert order.index(s25.MODEL_KEY) < order.index("bytedance/seedance-2")
    for group_name in ("fast", "i2v"):
        assert groups[group_name].count(s25.MODEL_KEY) == 1
        assert groups[group_name].index(s25.MODEL_KEY) < groups[group_name].index("bytedance/seedance-2")


def test_seedance25_product_description_lists_1080p() -> None:
    from bot.keyboards import models as keyboard_models

    s25_surface.install_seedance25_product_surface()
    assert "1080p" in keyboard_models.VIDEO_MODEL_DESC[s25.MODEL_KEY]
