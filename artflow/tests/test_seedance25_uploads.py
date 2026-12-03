import io
import json
import shutil
import subprocess
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api import seedance25_audio
from api.web import seedance25_uploads as uploads


def _file(name: str, content_type: str):
    return SimpleNamespace(filename=name, content_type=content_type)


def test_seedance25_upload_accepts_image_video_and_audio_families() -> None:
    assert uploads._kind_and_limit(_file("ref.webp", "image/webp")) == (
        "image",
        30 * 1024 * 1024,
        None,
    )
    assert uploads._kind_and_limit(_file("ref.mp4", "video/mp4")) == (
        "video",
        50 * 1024 * 1024,
        None,
    )
    assert uploads._kind_and_limit(_file("ref.wav", "audio/wav")) == (
        "audio",
        15_000_000,
        None,
    )


def test_seedance25_upload_rejects_unknown_reference_format() -> None:
    kind, limit, error = uploads._kind_and_limit(_file("ref.txt", "text/plain"))
    assert kind is None
    assert limit == 0
    assert "unsupported reference format" in str(error)


def test_seedance25_video_probe_accepts_valid_reference() -> None:
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 720, "height": 1280}],
        "format": {"duration": "12.633333"},
    }
    assert uploads._validate_video_probe(payload) is None


def test_seedance25_video_probe_rejects_too_long_reference() -> None:
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 720, "height": 1280}],
        "format": {"duration": "36.86"},
    }
    assert "2 and 30 seconds" in str(uploads._validate_video_probe(payload))


def test_seedance25_video_probe_rejects_low_pixel_count() -> None:
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 352, "height": 640}],
        "format": {"duration": "12"},
    }
    assert "pixel count" in str(uploads._validate_video_probe(payload)).lower()


def test_seedance25_upload_rejects_mkv_for_kie_reference_video() -> None:
    kind, limit, error = uploads._kind_and_limit(_file("ref.mkv", "video/x-matroska"))
    assert kind is None
    assert limit == 0
    assert "MP4 or MOV" in str(error)


@pytest.mark.asyncio
async def test_audio_upload_rejects_forged_mime_before_storage(monkeypatch):
    save_public = AsyncMock()
    monkeypatch.setattr(uploads, "save_public_file", save_public)
    file = SimpleNamespace(
        filename="track.mp3", content_type="audio/mpeg",
        read=AsyncMock(return_value=b"<html>not an audio stream</html>"),
    )
    response = await uploads.upload_seedance25_reference(file, user=SimpleNamespace(tg_id=123))
    assert getattr(response, "status_code", None) == 422
    assert "audio" in json.loads(response.body)["error"].lower()
    save_public.assert_not_called()
    assert file.read.call_args.args[0] == 15_000_001


def _wav(seconds: float) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as track:
        track.setnchannels(1)
        track.setsampwidth(2)
        track.setframerate(8000)
        track.writeframes(bytes(round(seconds * 8000) * 2))
    return buffer.getvalue()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="production audio probe requires ffprobe")
async def test_real_waveform_upload_is_private_and_enforces_account_and_total_duration(tmp_path, monkeypatch):
    private = tmp_path / "private"
    monkeypatch.setattr(seedance25_audio, "PRIVATE_AUDIO_ROOT", private)
    monkeypatch.setattr(uploads, "save_public_file", AsyncMock(side_effect=AssertionError("public media write")))
    owner = SimpleNamespace(tg_id=101)
    file = SimpleNamespace(
        filename="track wav.WAV", content_type="application/octet-stream",
        read=AsyncMock(return_value=_wav(16)),
    )
    response = await uploads.upload_seedance25_reference(file, user=owner)
    first = response["data"]["url"]
    assert first.startswith("seedance-audio:")
    assert response["data"]["duration_seconds"] == 16
    recovered = await seedance25_audio.validate_audio_references([first], owner_id=101)
    assert recovered[first].read_bytes() == _wav(16)
    with pytest.raises(ValueError, match="недоступен"):
        await seedance25_audio.validate_audio_references([first], owner_id=202)
    short = SimpleNamespace(filename="short.wav", content_type="audio/wav", read=AsyncMock(return_value=_wav(1)))
    assert (await uploads.upload_seedance25_reference(short, user=owner)).status_code == 422
    response = await uploads.upload_seedance25_reference(file, user=owner)
    with pytest.raises(ValueError, match="суммарно"):
        await seedance25_audio.validate_audio_references([first, response["data"]["url"]], owner_id=101)
    assert len(list(private.rglob("*.wav"))) == 2


@pytest.mark.asyncio
async def test_owned_recipe_keeps_audio_order_without_exposing_other_accounts(monkeypatch):
    first = "seedance-audio:" + "a" * 48 + ".mp3"
    second = "seedance-audio:" + "b" * 48 + ".wav"
    row = SimpleNamespace(
        user_id=4, model=uploads.MODEL_KEY, prompt="Follow the beat",
        input_params=json.dumps({"audio_ids": [
            first, second, "__apix_seedance25:generate_audio=false", "__apix_seedance25:identity_transfer=true",
        ]}),
    )
    monkeypatch.setattr(uploads.repo, "get_generation_by_id", AsyncMock(return_value=row))
    assert (await uploads.seedance25_owned_recipe(1, None, SimpleNamespace(id=5))).status_code == 404
    assert (await uploads.seedance25_owned_recipe(1, None, None)).status_code == 401
    response = await uploads.seedance25_owned_recipe(1, None, SimpleNamespace(id=4))
    assert response["data"]["audio_ids"] == [first, second]
    assert response["data"]["control_ids"] == [
        "__apix_seedance25:generate_audio=false", "__apix_seedance25:identity_transfer=true",
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="production audio tools required")
@pytest.mark.parametrize(("extension", "container"), [
    (".ogg", "ogg"), (".aac", "adts"), (".m4a", "ipod"), (".m4a", "adts"),
])
async def test_historical_api_upload_is_replayed_through_a_compatible_audio_format(
    tmp_path, monkeypatch, extension, container,
):
    source = tmp_path / f"voice{extension}"
    monkeypatch.setattr(seedance25_audio, "PRIVATE_AUDIO_ROOT", tmp_path / "private")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-f", container, str(source)],
        check=True, timeout=20,
    )
    link = f"https://apix.example/uploads/seedance25/audio/voice{extension}"
    monkeypatch.setattr(seedance25_audio, "local_upload_path_from_url", lambda value: source)
    local = await seedance25_audio.validate_audio_references([link], owner_id=101)
    content, suffix, mime = await seedance25_audio.provider_audio_file(local[link])
    assert suffix == ".mp3" and mime == "audio/mpeg"
    assert content != source.read_bytes()
    audio_id, length = await seedance25_audio.store_audio(content, "normalized.mp3", owner_id=101)
    assert audio_id.startswith("seedance-audio:") and 2.9 <= length <= 3.1
