from __future__ import annotations

import base64
import io
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from PIL import Image

from api import neironych_image_adapter as transport
from api import neironych_nano3 as nano3

RID = "d9307625-cff7-4341-8280-5a778154ccef"


def jpeg():
    image = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(image, format="JPEG")
    return base64.b64encode(image.getvalue()).decode()


@pytest.mark.asyncio
async def test_four_results_frozen_before_exact_post(monkeypatch):
    events = []
    saved = []
    async def freeze(rid, snapshot):
        assert rid == RID
        saved.append(snapshot)
        events.append("persist")

    def respond(request):
        events.append("post")
        assert request.url.path == "/v1/images/generations"
        assert request.headers["Idempotency-Key"] == RID
        assert request.headers["X-Client-Request-Id"] == RID
        assert json.loads(request.content) == json.loads(saved[0]["body_json"])
        assert "test-key" not in json.dumps(saved[0])
        return httpx.Response(200, json={"data": [{"b64_json": jpeg()} for _ in range(4)]})

    client = httpx.AsyncClient
    monkeypatch.setattr(transport.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(transport.settings, "NEIRONYCH_API_KEY", "test-key")
    monkeypatch.setattr(transport, "save_public_file", MagicMock(side_effect=[f"https://example.test/{i}.jpg" for i in range(4)]))
    urls = await nano3.generate(prompt="cup", n=4, request_id=RID, before_submit=freeze)
    assert urls == [f"https://example.test/{i}.jpg" for i in range(4)]
    assert events == ["persist", "post"]


@pytest.mark.asyncio
async def test_partial_response_is_not_a_completed_four_image_request(monkeypatch):
    def respond(request):
        return httpx.Response(200, json={"data": [{"b64_json": jpeg()}]})
    client = httpx.AsyncClient
    monkeypatch.setattr(transport.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(transport.settings, "NEIRONYCH_API_KEY", "test-key")
    save = MagicMock()
    monkeypatch.setattr(transport, "save_public_file", save)
    with pytest.raises(transport.NeironychImageError):
        await nano3.generate(prompt="cup", n=4, request_id=RID, before_submit=AsyncMock())
    save.assert_not_called()


@pytest.mark.asyncio
async def test_refused_admission_never_calls_provider(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(transport, "_generate_images", send)
    with pytest.raises(RuntimeError):
        await nano3.generate(prompt="cup", request_id=RID, before_submit=AsyncMock(side_effect=RuntimeError("not admitted")))
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_recovery_reuses_body_and_id(monkeypatch):
    monkeypatch.setattr(transport.settings, "NEIRONYCH_API_KEY", "test-key")
    payload = nano3.build_payload(prompt="cup", n=2)
    snapshot = nano3.snapshot(payload, RID)
    send = AsyncMock(return_value=["a", "b"])
    monkeypatch.setattr(transport, "_generate_images", send)
    assert await nano3.recover_completed(snapshot, RID) == ["a", "b"]
    send.assert_awaited_once_with(payload, request_id=RID, subdir=nano3.MODEL)
    snapshot["body_json"] += " "
    with pytest.raises(ValueError):
        await nano3.recover_completed(snapshot, RID)
