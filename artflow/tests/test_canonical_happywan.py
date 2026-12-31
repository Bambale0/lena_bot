"""Synthetic PostgreSQL + signed central API + real direct adapter fake HTTP."""

import json
import shutil
import subprocess
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select, update
from test_canonical_nb2_admission import pg  # noqa:F401
from test_internal_identity import SECRET, headers

from api import internal_catalog, internal_generation_read, internal_identity, public_files
from api.happywan_launch import HAPPYWAN_TARIFF_KEYS
from db import canonical_video_adapter as adapter
from db.canonical_generation_models import CanonicalSubmissionOutbox
from db.canonical_generation_worker import NeironychPhotos, run_once
from db.models import CreditLedgerEntry, Generation, GenerationType, ModelCost, User
from db.session import get_session


@pytest.mark.asyncio
async def test_happywan_late_success_exact_fractional_settlement(pg, monkeypatch, tmp_path):  # noqa:F811
    settings = internal_identity.settings
    for name in ("APIX_INTERNAL_LINK_ENABLED", "APIX_CANONICAL_CATALOG_ENABLED", "APIX_CANONICAL_GENERATION_ENABLED", "APIX_CANONICAL_GENERATION_WORKER_ENABLED"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", ["happywan"])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"happywan": [101]})
    monkeypatch.setattr(settings, "NEIRONYCH_API_BASE_URL", "https://supplier.test.invalid")
    monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-video-key")
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Requires ffmpeg and ffprobe for real synthetic playable file")
    fixture = tmp_path / "fixture.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=16x16:r=24", "-t", "2.75", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(fixture)], check=True)
    content = fixture.read_bytes()
    async with pg.begin() as s:
        for key in HAPPYWAN_TARIFF_KEYS:
            s.add(ModelCost(model_key=key, display_name=key, gen_type=GenerationType.video, credits=0.234567, is_active=True))
    app = FastAPI()
    app.include_router(internal_catalog.router)
    app.include_router(internal_generation_read.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    attempts = []
    keys = []
    current = "missing"
    provider_id = "synthetic-neironych-video-id"

    def handler(request):
        assert request.url.host == "supplier.test.invalid"
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "happywan"}]})
        assert request.headers["Authorization"] == "Bearer synthetic-video-key"
        if request.method == "POST":
            assert path == "/v1/videos/generations"
            key = request.headers["X-Client-Request-Id"]
            assert request.headers["Idempotency-Key"] == key
            assert key not in keys
            keys.append(key)
            attempts.append(json.loads(request.content))
            if len(keys) == 1:
                raise httpx.ReadTimeout("synthetic response lost", request=request)
            if len(keys) == 2:
                return httpx.Response(402, json={"detail": "insufficient_balance"})
            return httpx.Response(202, json={"request_id": "accepted-other", "client_request_id": key})
        assert request.method == "GET"
        if path.startswith("/api/v1/generations/by-client-request-id/"):
            if current in ("accepted-wrong", "accepted-failed"):
                assert path.endswith(keys[2])
                return httpx.Response(200, json={"id": "incorrect" if current == "accepted-wrong" else "accepted-other", "client_request_id": keys[2], "idempotency_key": keys[2], "model_slug": "happywan", "mode": "videos/generations", "resolution": "480p", "duration_seconds": 4, "aspect_ratio": "9:16", "status": "failed", "actual_charge_rub": "0.00"})
            assert path.endswith(keys[0])
            if current == "missing":
                return httpx.Response(404)
            return httpx.Response(200, json={"id": provider_id, "client_request_id": keys[0], "idempotency_key": "wrong" if current == "wrong-key" else keys[0], "model_slug": "happywan", "mode": "videos/generations", "resolution": "480p", "duration_seconds": 4, "aspect_ratio": None, "status": "timeout" if current == "timeout" else "processing" if current == "pending" else "completed"})
        if path == "/v1/videos/accepted-other":
            assert current == "accepted-failed"
            return httpx.Response(200, json={"request_id": "accepted-other", "client_request_id": keys[2], "status": "failed"})
        if path == f"/v1/videos/{provider_id}":
            return httpx.Response(200, json={"request_id": provider_id, "client_request_id": keys[0], "status": "done", "usage": {"billed_seconds": "4.01" if current == "over" else "2.75"}})
        assert path == f"/v1/videos/{provider_id}/content" and current == "done"
        assert request.headers["Range"].startswith("bytes=0-")
        return httpx.Response(200, content=content, headers={"Content-Type": "video/mp4"})

    original_http = httpx.AsyncClient
    monkeypatch.setattr(adapter.NeironychHappyWan, "_http", lambda self: original_http(base_url="https://supplier.test.invalid", transport=httpx.MockTransport(handler)))
    provider = NeironychPhotos()

    async def due():
        async with pg.begin() as s:
            await s.execute(update(CanonicalSubmissionOutbox).values(next_reconcile_at=datetime.now(timezone.utc)))

    async with original_http(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as client:
        base = "/internal/v1"

        async def get(path, actor=101):
            return await client.get(base + path, headers=headers("GET", base + path, actor=actor))

        async def post(path, body, actor=101):
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            return await client.post(base + path, content=raw, headers=headers("POST", base + path, actor=actor, body=raw))

        catalogue = (await get("/catalog")).json()["items"]
        assert catalogue == [{"model_key": "happywan", "provider_model": "happywan", "kind": "video", "contract_revision": adapter.REVISION, "variants": [{"mode": "text", "settings": adapter.SETTINGS, "max_prompt_bytes": 60000, "max_prompt_chars": 20000}]}]
        assert (await get("/catalog", 102)).json()["items"] == []
        assert (await post("/generations/quote", {"model": "happywan", "prompt": "Other account", **adapter.SETTINGS}, 102)).status_code == 503
        prompt = "Я" * 20000
        body = {"model": "happywan", "prompt": prompt, **adapter.SETTINGS}
        too_long = await post("/generations/quote", {**body, "prompt": prompt + "Я"})
        assert too_long.status_code == 422
        assert (await post("/generations/quote", {**body, "duration": 2})).status_code == 422
        q = await post("/generations/quote", body)
        assert q.status_code == 201, q.text
        assert q.json()["credits"] == "0.938268"
        request = {"quote_id": q.json()["quote_id"], "request_key": "happywan_test_1234567890"}
        admit = await post("/generations/admit", request)
        assert admit.status_code == 202, admit.text
        job = admit.json()
        assert job["credits"] == "0.938268" and job["actual_credits"] is None
        assert (await post("/generations/admit", request)).json()["job_id"] == job["job_id"]
        assert await run_once(pg, provider, enabled=True) == "unknown"
        assert attempts == [adapter.payload_for(prompt)]
        for tag in ("missing", "wrong-key", "timeout", "pending", "over"):
            current = tag
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == ("accepted" if tag == "pending" else "unknown")
            async with pg() as s:
                assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("2.061732")
        current = "done"
        await due()
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "done"
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "idle"
        done = (await get("/generations/" + job["job_id"])).json()
        assert done["actual_credits"] == "0.645060" and done["credits"] == "0.938268" and done["work_id"]
        media = await get(done["media_path"].removeprefix(base))
        assert media.status_code == 200 and media.content == content and media.headers["Content-Type"] == "video/mp4"
        assert (await get(done["media_path"].removeprefix(base), 102)).status_code == 404
        assert len(attempts) == 1
        async with pg() as s:
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("2.354940")
            gen = await s.get(Generation, int(done["work_id"]))
            assert gen.image_session_id is None and gen.gen_type == GenerationType.video
            billing = json.loads(gen.input_params)["happywan_billing"]
            assert billing["settled"] and billing["actual_billed_seconds"] == "2.75"
            ledger = (await s.scalars(select(CreditLedgerEntry).order_by(CreditLedgerEntry.id))).all()
            assert [Decimal(str(x.delta)) for x in ledger] == [Decimal("-0.938268"), Decimal("0.293208")]
        q2 = (await post("/generations/quote", {**body, "prompt": "Again"})).json()
        job2 = (await post("/generations/admit", {"quote_id": q2["quote_id"], "request_key": "happywan_test_2345678901"})).json()
        assert await run_once(pg, provider, enabled=True) == "failed"
        failed = (await get("/generations/" + job2["job_id"])).json()
        assert failed["status"] == "failed" and failed["actual_credits"] == "0.000000"
        async with pg() as s:
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("2.354940")
        assert len(attempts) == 2
        q3 = (await post("/generations/quote", {**body, "prompt": "Definitive async failure"})).json()
        job3 = (await post("/generations/admit", {"quote_id": q3["quote_id"], "request_key": "happywan_test_3456789012"})).json()
        assert await run_once(pg, provider, enabled=True) == "accepted"
        current = "accepted-wrong"
        await due()
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
        async with pg() as s:
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("1.416672")
        current = "accepted-failed"
        await due()
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "failed"
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "idle"
        failed3 = (await get("/generations/" + job3["job_id"])).json()
        assert failed3["status"] == "failed" and failed3["actual_credits"] == "0.000000"
        async with pg() as s:
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("2.354940")
        assert len(attempts) == 3
