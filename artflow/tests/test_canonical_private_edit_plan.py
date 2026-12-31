"""Exact ordered Neironych multipart semantics, no external traffic."""
import hashlib
import io
import json

import httpx
import pytest

from core.canonical_private_edit import exact_multipart_snapshot, files_digest, ordered_descriptors


@pytest.mark.asyncio
async def test_exact_multipart_plan_preserves_duplicate_slots():
    originals = [b"private-reference-A", b"private-reference-B", b"private-reference-A"]
    rows = [
        {"media_id": "id-a" if index != 1 else "id-b", "sha256": hashlib.sha256(data).hexdigest(),
         "size_bytes": len(data), "mime": "image/png", "kind": "image"}
        for index, data in enumerate(originals)
    ]
    refs = ordered_descriptors(rows)
    assert [ref["media_id"] for ref in refs] == ["id-a", "id-b", "id-a"]
    assert [ref["filename"] for ref in refs] == ["ref-01.png", "ref-02.png", "ref-03.png"]
    body = {"model": "nano-banana-2", "prompt": "test private prompt", "n": 1,
            "aspect_ratio": "1:1", "resolution": "1k", "response_format": "b64_json"}
    snapshot = exact_multipart_snapshot(body, refs, "fixture-id")
    expected = hashlib.sha256()
    for ref, content in zip(refs, originals):
        descriptor = json.dumps(["image[]", ref["filename"], "image/png", len(content),
                                 hashlib.sha256(content).hexdigest()]).encode()
        expected.update(len(descriptor).to_bytes(8, "big") + descriptor)
    assert snapshot["files_digest"] == expected.hexdigest()
    assert snapshot["request_hash"] == hashlib.sha256(
        ("images/edits\n" + json.dumps(body, sort_keys=True, separators=(",", ":")) + expected.hexdigest() + "\nprivate-edit-receipt:v1").encode()
    ).hexdigest()
    assert files_digest(list(reversed(refs))) != snapshot["files_digest"]

    # Mock transport verifies the actual multipart frame: one file per slot,
    # even if first and final bytes/opaque IDs are identical. No live URL/key.
    async def handler(request):
        wire = await request.aread()
        assert request.url.host == "fixture.invalid"
        assert request.url.path == "/v1/images/edits"
        assert request.headers["Idempotency-Key"] == "fixture-id"
        assert wire.count(b'name="image[]"') == 3
        assert wire.count(originals[0]) == 2 and wire.count(originals[1]) == 1
        assert wire.index(b"ref-01.png") < wire.index(b"ref-02.png") < wire.index(b"ref-03.png")
        assert b'name="n"\r\n\r\n1' in wire
        return httpx.Response(200, json={"fixture": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await client.post("https://fixture.invalid/v1/images/edits", data=body,
                                     headers={"Idempotency-Key": "fixture-id", "X-Client-Request-Id": "fixture-id"},
                                     files=[(ref["field"], (ref["filename"], io.BytesIO(data), ref["mime"]))
                                            for ref, data in zip(refs, originals)])
        assert response.status_code == 200
