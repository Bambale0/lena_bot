"""Exercise the documented future smoke plan without production credentials or spend."""
import json

import httpx

from api.provider_contract_catalog import ALL_CONTRACTS
from scripts.run_provider_live_smoke import _run_case


def test_nano3_manifest_uses_real_studio_submit_and_status_routes():
    config = next(item for item in ALL_CONTRACTS if item.contract_id == "image.nano3")
    assert config.live_smoke_id == config.contract_id
    requests = []

    def transport(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["model"] == "nano-banana-3"
            assert body["count"] == 1 and body["quality"] == "1K"
            assert "params" not in body
            return httpx.Response(202, json={"status": "pending", "id": 123})
        return httpx.Response(200, json={"status": "done", "result_url": "https://example.test/qa.png"})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert _run_case(client, "https://example.test", "image.nano3", poll_interval=0)["status"] == "completed"

    assert requests == [("POST", "/api/v1/generate/image"), ("GET", "/api/v1/generations/123")]
