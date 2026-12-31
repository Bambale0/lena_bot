"""NB3/Pro exact completed-cache retrieval; fake supplier fences one upstream."""

import base64
import io
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import select, update
from test_canonical_nb2_admission import pg  # noqa:F401
from test_internal_identity import SECRET, headers

from api import internal_catalog, internal_generation_read, internal_identity, public_files
from api import neironych_image_adapter as transport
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
@pytest.mark.parametrize(
    "model,revision,price",
    [
        ("nano-banana-3", "canonical-nb3-text-1k-1to1-v1", Decimal("1.2")),
        ("nano-banana-pro", "canonical-nbpro-text-1k-1to1-v1", Decimal("1.4")),
        ("muse-image-2", "canonical-muse2-text-1k-1to1-v1", Decimal("0.83")),
        ("seedream/5-pro-text-to-image", "canonical-seedream5-text-basic-1to1-v1", Decimal("0.67")),
    ],
)
async def test_exact_completed_cache_never_duplicates_upstream(
    pg, monkeypatch, tmp_path, model, revision, price  # noqa:F811
):  # noqa:F811
    settings = internal_identity.settings
    seedream = model == "seedream/5-pro-text-to-image"
    provider_model = "seedream-5.0-pro" if seedream else model
    quality = "basic" if seedream else "1K"
    tariff_key = model + "__quality=basic" if seedream else model
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", [model])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {model: [101]})
    monkeypatch.setattr(settings, "NEIRONYCH_API_BASE_URL", "https://supplier.test.invalid")
    monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-cache-key")
    if seedream:
        monkeypatch.setattr(settings, "SEEDREAM_5_PRIMARY_PROVIDER", "neironych")
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(buf, format="PNG")
    content = buf.getvalue()
    encoded = base64.b64encode(content).decode()
    async with pg.begin() as s:
        s.add(
            ModelCost(
                model_key=model,
                display_name=model,
                gen_type=GenerationType.image,
                credits=0.91 if seedream else float(price),
                is_active=True,
            )
        )
        if seedream:
            s.add(ModelCost(model_key=tariff_key, display_name="Seedream basic", gen_type=GenerationType.image, credits=float(price), is_active=True))
            s.add(ProviderRoutingSetting(model_key=provider_model, primary_provider="neironych"))
        elif model == "nano-banana-pro":
            s.add(ProviderRoutingSetting(model_key=model, primary_provider="neironych"))
    app = FastAPI()
    app.include_router(internal_catalog.router)
    app.include_router(internal_generation_read.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    path = "/internal/v1"
    upstream = []
    posts = []
    reads = []
    cache = {}
    status_sequence = [
        "not_found",
        "processing",
        "wrong_id",
        "wrong_key",
        "wrong_model",
        "wrong_mode",
        "wrong_resolution",
        "wrong_aspect",
        *(["timeout"] if model == "muse-image-2" or seedream else []),
        "completed",
        "completed",
        "completed",
    ]
    completed_receipt = False

    def handler(request):
        nonlocal completed_receipt
        assert request.url.host == "supplier.test.invalid"
        assert request.headers["Authorization"] == "Bearer synthetic-cache-key"
        if request.method == "POST":
            assert request.url.path == "/v1/images/generations"
            key = request.headers["Idempotency-Key"]
            assert request.headers["X-Client-Request-Id"] == key
            payload = json.loads(request.content)
            assert (
                payload["model"] == provider_model
                and payload["resolution"] == "1k"
                and payload["aspect_ratio"] == "1:1"
                and payload["n"] == 1
                and payload["response_format"] == "b64_json"
            )
            posts.append((key, payload))
            if key not in cache:
                if upstream:
                    # Second customer's independently approved job is refused
                    # before provider submission; no new paid upstream call.
                    return httpx.Response(402, json={"error": {"code": "insufficient_funds"}})
                upstream.append((key, payload))
                cache[key] = payload
                raise httpx.ReadTimeout("lost sync response", request=request)
            assert completed_receipt and cache[key] == payload
            # Cached retrieval failure cannot create a new paid request.
            if len(posts) == 2:
                raise httpx.ReadTimeout("cached transport lost", request=request)
            if len(posts) == 3:
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": [{"b64_json": encoded}]})
        assert request.method == "GET"
        key = request.url.path.split("/")[-1]
        assert key in cache
        tag = status_sequence.pop(0)
        reads.append(tag)
        completed_receipt = tag == "completed"
        if tag == "not_found":
            return httpx.Response(404, json={"detail": "generation_not_found"})
        receipt = {
            "model_slug": provider_model,
            "client_request_id": key,
            "idempotency_key": key,
            "mode": "images/generations",
            "resolution": "1K",
            "aspect_ratio": None,
            "status": tag if tag in ("processing", "timeout") else "completed",
            "result_url": None,
            "result_urls": [],
        }
        if tag == "wrong_id":
            receipt["client_request_id"] = "other"
        if tag == "wrong_key":
            receipt["idempotency_key"] = "other"
        if tag == "wrong_model":
            receipt["model_slug"] = "other"
        if tag == "wrong_mode":
            receipt["mode"] = "images/edits"
        if tag == "wrong_resolution":
            receipt["resolution"] = "4K"
        if tag == "wrong_aspect":
            receipt["aspect_ratio"] = "16:9"
        return httpx.Response(200, json=receipt)

    original_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        return original_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(transport.httpx, "AsyncClient", fake_client)
    provider = NeironychPhotos()

    async def due():
        async with pg.begin() as s:
            await s.execute(
                update(CanonicalSubmissionOutbox)
                .where(CanonicalSubmissionOutbox.state == "unknown")
                .values(next_reconcile_at=datetime.now(timezone.utc))
            )

    async with original_client(
        transport=ASGITransport(app=app), base_url="https://test.example"
    ) as client:

        async def get(target, actor=101):
            return await client.get(target, headers=headers("GET", target, actor=actor))

        async def post(subpath, body, actor=101):
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            target = path + subpath
            return await client.post(
                target, content=raw, headers=headers("POST", target, actor=actor, body=raw)
            )

        variants = (await get(path + "/catalog")).json()["items"]
        assert variants == [
            {
                "model_key": model,
                "provider_model": provider_model,
                "kind": "image",
                "contract_revision": revision,
                "variants": [
                    {
                        "mode": "text",
                        "settings": {"quality": quality, "aspect_ratio": "1:1", "count": 1},
                        "max_prompt_bytes": 20000 if seedream else 16000,
                        "max_prompt_chars": 5000 if seedream else None,
                    }
                ],
            }
        ]
        assert (await get(path + "/catalog", 102)).json()["items"] == []
        if model == "muse-image-2":
            # Neironych catalog presence alone cannot activate TG KIE-only Lite.
            monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", [model, "nano-banana-2-lite"])
            monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {model: [101], "nano-banana-2-lite": [101]})
            assert (await get(path + "/catalog")).json()["items"] == variants
            assert (await post("/generations/quote", {"model": "nano-banana-2-lite", "prompt": "text", "quality": "1K", "aspect_ratio": "1:1", "count": 1})).status_code == 422
        body = {
            "model": model,
            "prompt": "😀" * 5000 if seedream else "red ball",
            "quality": quality,
            "aspect_ratio": "1:1",
            "count": 1,
        }
        if seedream:
            assert (await post("/generations/quote", body | {"quality": "1K"})).status_code == 422
            assert (await post("/generations/quote", body | {"prompt": body["prompt"] + "😀"})).status_code == 422
            assert (await post("/generations/quote", body | {"model": provider_model})).status_code == 422
            async with pg.begin() as s:
                await s.execute(update(ProviderRoutingSetting).where(ProviderRoutingSetting.model_key == provider_model).values(primary_provider="kie"))
            assert (await get(path + "/catalog")).json()["items"] == []
            assert (await post("/generations/quote", body)).status_code == 422
            async with pg.begin() as s:
                await s.execute(update(ProviderRoutingSetting).where(ProviderRoutingSetting.model_key == provider_model).values(primary_provider="neironych"))
        if model == "muse-image-2" or seedream:
            monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "")
            assert (await get(path + "/catalog")).json()["items"] == []
            assert (await post("/generations/quote", body)).status_code == 422
            monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-cache-key")
        q = await post("/generations/quote", body)
        assert q.status_code == 201 and Decimal(q.json()["credits"]) == price
        if model == "muse-image-2" or seedream:
            async with pg.begin() as s:
                await s.execute(update(ModelCost).where(ModelCost.model_key == tariff_key).values(credits=0.84))
            stale = await post("/generations/admit", {"quote_id": q.json()["quote_id"], "request_key": "model_stale_12345678"})
            assert stale.status_code == 409 and not posts
            async with pg.begin() as s:
                await s.execute(update(ModelCost).where(ModelCost.model_key == tariff_key).values(credits=float(price)))
        a = await post(
            "/generations/admit",
            {"quote_id": q.json()["quote_id"], "request_key": "model_original_12345"},
        )
        assert a.status_code == 202 and a.json()["model"] == model
        target = path + "/generations/" + a.json()["job_id"]
        assert await run_once(pg, provider, enabled=True) == "unknown"
        assert len(upstream) == 1 and len(posts) == 1
        async with pg() as s:
            out = await s.scalar(select(CanonicalSubmissionOutbox))
            snapshot = out.provider_snapshot
            assert (
                snapshot["request_id"] == posts[0][0]
                and json.loads(snapshot["body_json"]) == posts[0][1]
            )
            assert await s.scalar(select(User.credits).where(User.tg_id == 1)) == float(
                Decimal(3) - price
            )
            if seedream:
                assert snapshot["model_key"] == model and snapshot["provider_model"] == provider_model
                assert posts[0][1]["prompt"] == body["prompt"]
        assert await run_once(pg, provider, enabled=True) == "idle"
        if seedream:
            monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "changed-key")
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
            assert not reads and len(posts) == 1
            monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-cache-key")
        for _ in range(9 if model == "muse-image-2" or seedream else 8):
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
            assert len(posts) == 1 and len(upstream) == 1
        for expected in ("unknown", "unknown", "done"):
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == expected
            assert len(upstream) == 1
        assert len(posts) == 4 and all(x == posts[0] for x in posts)
        status = (await get(target)).json()
        assert status["status"] == "done" and status["work_id"]
        media = await get(status["media_path"])
        assert media.status_code == 200 and media.content == content
        assert (await get(status["media_path"], 102)).status_code == 404
        q2 = await post("/generations/quote", body | {"prompt": "refused"})
        a2 = await post(
            "/generations/admit",
            {"quote_id": q2.json()["quote_id"], "request_key": "model_refused_123456"},
        )
        assert a2.status_code == 202
        assert await run_once(pg, provider, enabled=True) == "failed"
        assert await run_once(pg, provider, enabled=True) == "idle"
        assert len(upstream) == 1 and len(posts) == 5
        async with pg() as s:
            assert (
                Decimal(str(await s.scalar(select(User.credits).where(User.tg_id == 1))))
                == Decimal(3) - price
            )
            assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 3
            gen = await s.scalar(select(Generation).where(Generation.id == int(status["work_id"])))
            assert gen.model == model
        # A conflicting explicit route makes the catalog empty.
        async with pg.begin() as s:
            if seedream:
                await s.execute(update(ProviderRoutingSetting).where(ProviderRoutingSetting.model_key == provider_model).values(primary_provider="kie"))
            elif model == "nano-banana-pro":
                await s.execute(
                    update(ProviderRoutingSetting)
                    .where(ProviderRoutingSetting.model_key == model)
                    .values(primary_provider="nexus")
                )
            else:
                s.add(ProviderRoutingSetting(model_key=model, primary_provider="nexus"))
        assert (await get(path + "/catalog")).json()["items"] == []
