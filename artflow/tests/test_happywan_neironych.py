from __future__ import annotations

import json

import httpx
import pytest

from api.happywan_contract import build_happywan_payload
from api.happywan_neironych import submit_happywan
from api.neironych_seedance import NeironychSubmissionUnknown
from api.neironych_seedance_runtime import SubmissionContext
from core.config import settings

PHOTO = "https://media.example/photo.jpg"
VIDEO = "https://media.example/source.mp4"
AUDIO = "https://media.example/track.mp3"


def recipe(**changes):
    return {
        "prompt": "Animate Image10 with @Video 1 and Audio1. FileImage1 stays literal.",
        "image_urls": [f"{PHOTO}?slot={i}" for i in range(1, 11)],
        "video_urls": [VIDEO],
        "audio_urls": [AUDIO],
        "duration": 45,
        "resolution": "1080P",
        "aspect_ratio": "9:16",
        "generate_audio": False,
        **changes,
    }


def test_mixed_reference_wire_contract():
    result = build_happywan_payload(recipe())
    assert result == {
        "model": "happywan",
        "prompt": "Animate @Image 10 with @Video 1 and @Audio 1. FileImage1 stays literal.",
        "reference_images": [{"url": f"{PHOTO}?slot={i}"} for i in range(1, 11)],
        "reference_videos": [{"url": VIDEO}],
        "reference_audios": [{"url": AUDIO}],
        "duration": 45,
        "resolution": "1080p",
        "aspect_ratio": "9:16",
        "generate_audio": False,
        "n": 1,
    }


def test_edit_omits_output_duration_and_geometry():
    result = build_happywan_payload({
        "prompt": "Recolor @Video 1",
        "scenario": "edit",
        "video_urls": [VIDEO],
    })
    assert result["omni_reference_task_type"] == "edit"
    assert result["reference_videos"] == [{"url": VIDEO}]
    assert "duration" not in result
    assert "aspect_ratio" not in result


@pytest.mark.parametrize("changes", [
    {"duration": 46}, {"duration": -1}, {"duration": True}, {"generate_audio": 0},
    {"scenario": "extend"}, {"start_image": PHOTO}, {"end_image": PHOTO}, {"seed": 0},
    {"prompt": "Animate Image11"}, {"video_urls": ["http://media.example/source.mp4"]},
    {"image_urls": [PHOTO] * 51}, {"video_urls": [VIDEO] * 11},
    {"audio_urls": [AUDIO] * 11}, {"omni_reference_task_type": "auto"},
])
def test_rejects_unsupported_or_out_of_range_input(changes):
    with pytest.raises(ValueError):
        build_happywan_payload(recipe(**changes))



def test_text_duration_minimum_and_audio_only():
    plain = build_happywan_payload({"prompt": "A bird in fog", "duration": 2})
    assert plain["duration"] == 2
    assert plain["resolution"] == "720p"
    assert plain["aspect_ratio"] == "adaptive"
    assert "reference_images" not in plain
    audio = build_happywan_payload({"prompt": "Follow Audio1", "audio_urls": [AUDIO]})
    assert audio["reference_audios"] == [{"url": AUDIO}]


def test_maximum_references_preserve_slot_order_and_multiplicity():
    request = {
        "prompt": "Use Image50 with Video10 and Audio10",
        "image_urls": [PHOTO] * 50,
        "video_urls": [VIDEO] * 10,
        "audio_urls": [AUDIO] * 10,
    }
    result = build_happywan_payload(request)
    assert result["prompt"] == "Use @Image 50 with @Video 10 and @Audio 10"
    assert len(result["reference_images"]) == 50
    assert len(result["reference_videos"]) == 10
    assert len(result["reference_audios"]) == 10
    assert request["prompt"] == "Use Image50 with Video10 and Audio10"



@pytest.mark.asyncio
@pytest.mark.parametrize("published, status_code", [(False, 202), (True, 202), (True, 503)])
async def test_admission_checks_catalog_and_journals_before_one_post(monkeypatch, published, status_code):
    client_id = "d4496f2e-37d8-4b87-bba2-330374892b49"
    events = []

    async def journal(key, digest):
        assert key == "apix-happywan-1"
        assert len(digest) == 64
        events.append("journal")

    async def gateway(request):
        if request.method == "GET":
            assert request.url.path == "/v1/models"
            events.append("catalog")
            return httpx.Response(200, json={"data": [{"id": "happywan" if published else "wan-3"}]})
        assert request.url.path == "/v1/videos/generations"
        assert request.headers["X-Client-Request-Id"] == client_id
        assert request.headers["Idempotency-Key"] == "apix-happywan-1"
        assert json.loads(request.content)["model"] == "happywan"
        events.append("post")
        return httpx.Response(status_code, json={"request_id": "hw-1", "client_request_id": client_id})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(gateway), **kwargs),
    )
    monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "fixture")
    context = SubmissionContext(client_request_id=client_id, before_submit=journal)

    if not published:
        with pytest.raises(ValueError, match="unavailable"):
            await submit_happywan(recipe(), idempotency_key="apix-happywan-1", submission_context=context)
        assert events == ["catalog"]
    elif status_code == 503:
        with pytest.raises(NeironychSubmissionUnknown):
            await submit_happywan(recipe(), idempotency_key="apix-happywan-1", submission_context=context)
        assert events == ["catalog", "journal", "post"]
    else:
        task_id = await submit_happywan(
            recipe(), idempotency_key="apix-happywan-1", submission_context=context,
        )
        assert task_id == "hw-1"
        assert events == ["catalog", "journal", "post"]
