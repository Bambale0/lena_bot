"""Seedance direct model mapping, canonical quote, fixed exact usage, lost-response GET only."""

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
from core.model_pricing import pricing_variant_key
from db import canonical_video_adapter as adapter
from db.canonical_generation_models import CanonicalSubmissionOutbox
from db.canonical_generation_worker import NeironychPhotos, run_once
from db.models import (
    CreditLedgerEntry,
    Generation,
    GenerationType,
    ModelCost,
    ProviderRoutingSetting,
    User,
)
from db.session import get_session


@pytest.mark.asyncio
async def test_exact_seedance_direct_fixed_usage_and_late_result(pg, monkeypatch, tmp_path):  # noqa:F811
    settings = internal_identity.settings
    model = adapter.SEEDANCE_MODEL
    provider_model = adapter.SEEDANCE_PROVIDER_MODEL
    for name in ("APIX_INTERNAL_LINK_ENABLED", "APIX_CANONICAL_CATALOG_ENABLED", "APIX_CANONICAL_GENERATION_ENABLED", "APIX_CANONICAL_GENERATION_WORKER_ENABLED"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", [model])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {model: [101]})
    monkeypatch.setattr(settings, "NEIRONYCH_API_BASE_URL", "https://supplier.test.invalid")
    monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-seedance-key")
    monkeypatch.setattr(settings, "SEEDANCE_PRIMARY_PROVIDER", "neironych")
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Requires ffmpeg and ffprobe for real synthetic playable file")
    fixture = tmp_path / "seedance.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=16x16:r=24", "-t", "4", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(fixture)], check=True)
    content = fixture.read_bytes()
    variant = pricing_variant_key(model, duration=4, resolution="480p")
    async with pg.begin() as s:
        for key, rate in ((model, 0.6), (pricing_variant_key(model, resolution="480p"), 0.5), (variant, 0.234567)):
            s.add(ModelCost(model_key=key, display_name=key, gen_type=GenerationType.video, credits=rate, is_active=True))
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
    provider_id = "seedance-fake-job"

    def handler(request):
        assert request.url.host == "supplier.test.invalid"
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": provider_model}]})
        assert request.headers["Authorization"] == "Bearer synthetic-seedance-key"
        if request.method == "POST":
            assert path == "/v1/videos/generations"
            key = request.headers["X-Client-Request-Id"]
            assert request.headers["Idempotency-Key"] == key and key not in keys
            keys.append(key)
            attempts.append(json.loads(request.content))
            if len(keys) == 1:
                raise httpx.ReadTimeout("synthetic response lost", request=request)
            return httpx.Response(402, json={"detail": "insufficient_balance"})
        assert request.method == "GET"
        if path.startswith("/api/v1/generations/by-client-request-id/"):
            assert path.endswith(keys[0])
            if current == "missing":
                return httpx.Response(404)
            return httpx.Response(200, json={"id": provider_id, "client_request_id": keys[0], "idempotency_key": keys[0], "model_slug": model if current == "wrong-product" else provider_model, "mode": "videos/generations", "resolution": "480p", "duration_seconds": 4, "aspect_ratio": None, "status": "timeout" if current == "timeout" else "processing" if current == "pending" else "completed"})
        if path == f"/v1/videos/{provider_id}":
            usage = {} if current == "missing-usage" else {"billed_seconds": {"wrong-usage": 3, "string-usage": "4", "bool-usage": True, "done": 4}[current]}
            return httpx.Response(200, json={"request_id": provider_id, "client_request_id": keys[0], "status": "done", "usage": usage})
        assert path == f"/v1/videos/{provider_id}/content" and current == "done"
        assert request.headers["Range"].startswith("bytes=0-")
        return httpx.Response(200, content=content, headers={"Content-Type": "video/mp4"})

    original_http = httpx.AsyncClient
    monkeypatch.setattr(adapter.NeironychSeedance25, "_http", lambda self: original_http(base_url="https://supplier.test.invalid", transport=httpx.MockTransport(handler)))
    provider = NeironychPhotos()

    async def due():
        async with pg.begin() as s:
            await s.execute(update(CanonicalSubmissionOutbox).values(next_reconcile_at=datetime.now(timezone.utc)))

    async with original_http(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as client:
        prefix = "/internal/v1"

        async def get(path, actor=101):
            return await client.get(prefix + path, headers=headers("GET", prefix + path, actor=actor))

        async def post(path, body, actor=101):
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            return await client.post(prefix + path, content=raw, headers=headers("POST", prefix + path, actor=actor, body=raw))

        catalog = (await get("/catalog")).json()["items"]
        assert catalog == [{"model_key": model, "provider_model": provider_model, "kind": "video", "contract_revision": adapter.SEEDANCE_REVISION, "variants": [{"mode": "text", "settings": adapter.SETTINGS, "max_prompt_bytes": 40000, "max_prompt_chars": None}]}]
        assert (await get("/catalog", 102)).json()["items"] == []
        prompt = "Я" * 20000
        body = {"model": model, "prompt": prompt, **adapter.SETTINGS}
        assert (await post("/generations/quote", {**body, "prompt": prompt + "Я"})).status_code == 422
        assert (await post("/generations/quote", {**body, "generate_audio": True})).status_code == 422
        assert (await post("/generations/quote", {**body, "model": provider_model})).status_code in (422, 503)
        assert (await post("/generations/quote", body, 102)).status_code == 503
        monkeypatch.setattr(settings, "SEEDANCE_PRIMARY_PROVIDER", "kieai")
        assert (await get("/catalog")).json()["items"] == []
        assert (await post("/generations/quote", body)).status_code == 422
        monkeypatch.setattr(settings, "SEEDANCE_PRIMARY_PROVIDER", "neironych")
        async with pg.begin() as s:
            s.add(ProviderRoutingSetting(model_key=model, primary_provider="kieai"))
        assert (await get("/catalog")).json()["items"] == []
        async with pg.begin() as s:
            await s.execute(update(ProviderRoutingSetting).where(ProviderRoutingSetting.model_key == model).values(primary_provider="neironych"))
        q = await post("/generations/quote", body)
        assert q.status_code == 201, q.text
        assert q.json()["credits"] == "0.938268"
        admission = {"quote_id": q.json()["quote_id"], "request_key": "seedance_test_1234567890"}
        # A tariff change between quote/admission must reject before any debit or POST.
        async with pg.begin() as s:
            await s.execute(update(ModelCost).where(ModelCost.model_key == variant).values(credits=0.25))
        assert (await post("/generations/admit", admission)).status_code == 409
        async with pg.begin() as s:
            await s.execute(update(ModelCost).where(ModelCost.model_key == variant).values(credits=0.234567))
        job_response = await post("/generations/admit", admission)
        assert job_response.status_code == 202, job_response.text
        job = job_response.json()
        assert job["credits"] == "0.938268" and job["actual_credits"] is None
        assert (await post("/generations/admit", admission)).json()["job_id"] == job["job_id"]
        assert await run_once(pg, provider, enabled=True) == "unknown"
        assert attempts == [{"model": provider_model, "prompt": prompt, "resolution": "480p", "duration": 4, "aspect_ratio": "9:16", "generate_audio": False}]
        for tag in ("missing", "wrong-product", "timeout", "pending", "missing-usage", "wrong-usage", "string-usage", "bool-usage"):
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
        assert done["model"] == model and done["actual_credits"] == done["credits"] == "0.938268" and done["work_id"]
        media = await get(done["media_path"].removeprefix(prefix))
        assert media.status_code == 200 and media.content == content and media.headers["Content-Type"] == "video/mp4"
        assert (await get(done["media_path"].removeprefix(prefix), 102)).status_code == 404
        assert len(attempts) == 1
        async with pg() as s:
            gen = await s.get(Generation, int(done["work_id"]))
            assert gen.image_session_id is None and gen.gen_type == GenerationType.video
            billing = json.loads(gen.input_params)["canonical_seedance_billing"]
            assert billing["settled"] and billing["actual_billed_seconds"] == "4" and billing["refunded_credits"] == "0.000000"
            ledger = (await s.scalars(select(CreditLedgerEntry).order_by(CreditLedgerEntry.id))).all()
            assert [Decimal(str(x.delta)) for x in ledger] == [Decimal("-0.938268")]
        q2 = (await post("/generations/quote", {**body, "prompt": "Again"})).json()
        job2 = (await post("/generations/admit", {"quote_id": q2["quote_id"], "request_key": "seedance_test_2345678901"})).json()
        assert await run_once(pg, provider, enabled=True) == "failed"
        failed = (await get("/generations/" + job2["job_id"])).json()
        assert failed["status"] == "failed" and failed["actual_credits"] == "0.000000"
        async with pg() as s:
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal("2.061732")
        assert len(attempts) == 2
