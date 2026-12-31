"""GPT fixed TG retail and actual provider charge proof, preserved candidate/raw bytes."""

import base64
import hashlib
import io
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import select, update
from test_canonical_nb2_admission import pg  # noqa:F401
from test_internal_identity import SECRET, headers

from api import internal_catalog, internal_generation_read, internal_identity, public_files
from db import canonical_gpt_adapter as gpt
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
@pytest.mark.parametrize("model,scenario", [(gpt.GPT2, "candidate"), (gpt.SUNBURST, "corrupt"), (gpt.SUNBURST, "lost"), (gpt.GPT2, "url")])
async def test_gpt_receipt_charge_and_candidate_recovery(pg, monkeypatch, tmp_path, model, scenario):  # noqa:F811
    settings = internal_identity.settings
    assert type(settings).model_fields["APIX_CANONICAL_GPT_CANDIDATE_DIR"].default == ""
    provider_model = gpt.MODELS[model]
    for flag in ("APIX_INTERNAL_LINK_ENABLED", "APIX_CANONICAL_CATALOG_ENABLED", "APIX_CANONICAL_GENERATION_ENABLED", "APIX_CANONICAL_GENERATION_WORKER_ENABLED"):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", [model])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {model: [101]})
    monkeypatch.setattr(settings, "NEIRONYCH_API_BASE_URL", "https://supplier.test.invalid")
    monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-gpt-key")
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    public_root = tmp_path / "public"
    private_root = tmp_path / "private"
    public_root.mkdir()
    private_root.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GPT_CANDIDATE_DIR", str(private_root))
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", public_root)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", public_root)
    # Supplier actually returned 4K long edge instead of requested 2048².
    # Do NOT reject or transcode these verified original bytes solely for size.
    def image_bytes(color):
        buf = io.BytesIO()
        Image.new("RGB", (4096, 8), color).save(buf, format="PNG")
        return buf.getvalue()

    content = image_bytes("red")
    other = image_bytes("blue")
    price = Decimal("0.91")
    async with pg.begin() as s:
        s.add(ModelCost(model_key=model, display_name=model, gen_type=GenerationType.image, credits=float(price), is_active=True))
        s.add(ProviderRoutingSetting(model_key=provider_model, primary_provider="neironych"))
    app = FastAPI()
    app.include_router(internal_catalog.router)
    app.include_router(internal_generation_read.router)
    app.mount("/static/upload", StaticFiles(directory=str(public_root)))

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    attempts = []
    upstream = []
    current = "missing"
    keys = []
    provider_id = "synthetic-gpt-generation"

    def handler(request):
        assert request.url.host == "supplier.test.invalid"
        assert request.headers["Authorization"] == "Bearer synthetic-gpt-key"
        if request.method == "POST":
            assert request.url.path == "/v1/images/generations"
            payload = json.loads(request.content)
            key = request.headers["Idempotency-Key"]
            assert request.headers["X-Client-Request-Id"] == key
            attempts.append((key, payload))
            assert payload == {"model": provider_model, "prompt": "A product photo" if not upstream or key == keys[0] else "refuse", "n": 1, "size": "2048x2048", "quality": "medium", "response_format": "b64_json"}
            if key not in keys:
                keys.append(key)
                if upstream:
                    return httpx.Response(402, json={"error": {"code": "insufficient_funds"}})
                upstream.append((key, payload))
                if scenario == "lost":
                    raise httpx.ReadTimeout("lost response", request=request)
                if scenario == "url":
                    return httpx.Response(200, json={"data": [{"url": "https://media.test.invalid/original"}]})
                return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(content).decode()}]})
            assert key == keys[0] and upstream[0] == (key, payload)
            assert current in ("cache-wrong", "cache-error", "done")
            if current == "cache-error":
                raise httpx.ReadTimeout("lost cached response", request=request)
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(other if current == "cache-wrong" else content).decode()}]})
        assert request.method == "GET" and request.url.path.endswith(keys[0])
        if current == "missing":
            return httpx.Response(404)
        body = {"id": provider_id, "client_request_id": keys[0], "idempotency_key": keys[0], "model_slug": provider_model, "mode": "images/generations", "resolution": "4K", "aspect_ratio": None, "status": "completed", "partner_price_rub": "4.00", "actual_charge_rub": "3.50", "result_url": None, "result_urls": []}
        if current == "wrong-key":
            body["idempotency_key"] = "wrong"
        if current == "wrong-model":
            body["model_slug"] = "other"
        if current == "wrong-tier":
            body["resolution"] = "8K"
        if current == "wrong-aspect":
            body["aspect_ratio"] = "16:9"
        if current == "wrong-id":
            body["id"] = "other"
        if current == "pending":
            body["status"] = "processing"
        if current == "timeout":
            body["status"] = "timeout"
        if current == "missing-cost":
            body["actual_charge_rub"] = None
        if current == "zero-cost":
            body["actual_charge_rub"] = "0.00"
        if current == "over-cost":
            body["actual_charge_rub"] = "4.01"
        if current == "bad-cost":
            body["actual_charge_rub"] = "NaN"
        if scenario == "url" and current == "done":
            body["result_url"] = "https://media.test.invalid/original"
        return httpx.Response(200, json=body)

    original_http = httpx.AsyncClient
    monkeypatch.setattr(gpt.httpx, "AsyncClient", lambda *a, **kw: original_http(*a, transport=httpx.MockTransport(handler), **kw))
    async def download(url):
        assert scenario == "url" and current == "done" and url == "https://media.test.invalid/original"
        return content, "image/png"

    monkeypatch.setattr(public_files, "download_public_url", download)
    provider = NeironychPhotos()

    async def due():
        async with pg.begin() as s:
            await s.execute(update(CanonicalSubmissionOutbox).values(next_reconcile_at=datetime.now(timezone.utc)))

    async with original_http(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as client:
        prefix = "/internal/v1"

        async def get(path, actor=101):
            return await client.get(prefix + path, headers=headers("GET", prefix + path, actor=actor))

        async def post(path, body, actor=101):
            raw = json.dumps(body, separators=(",", ":")).encode()
            return await client.post(prefix + path, content=raw, headers=headers("POST", prefix + path, actor=actor, body=raw))

        expected = [{"model_key": model, "provider_model": provider_model, "kind": "image", "contract_revision": gpt.REVISIONS[model], "variants": [{"mode": "text", "settings": {"quality": "2K", "aspect_ratio": "1:1", "count": 1}, "max_prompt_bytes": 16000, "max_prompt_chars": None}]}]
        assert (await get("/catalog")).json()["items"] == expected
        monkeypatch.setattr(settings, "APIX_CANONICAL_GPT_CANDIDATE_DIR", str(public_root))
        assert (await get("/catalog")).json()["items"] == []
        monkeypatch.setattr(settings, "APIX_CANONICAL_GPT_CANDIDATE_DIR", "")
        assert (await get("/catalog")).json()["items"] == []
        monkeypatch.setattr(settings, "APIX_CANONICAL_GPT_CANDIDATE_DIR", str(private_root))
        private_root.chmod(0o755)
        assert (await get("/catalog")).json()["items"] == []
        private_root.chmod(0o700)
        assert (await get("/catalog", 102)).json()["items"] == []
        body = {"model": model, "prompt": "A product photo", "quality": "2K", "aspect_ratio": "1:1", "count": 1}
        assert (await post("/generations/quote", body | {"quality": "1K"})).status_code == 422
        assert (await post("/generations/quote", body | {"aspect_ratio": "16:9"})).status_code == 422
        assert (await post("/generations/quote", body, 102)).status_code == 503
        async with pg.begin() as s:
            await s.execute(update(ProviderRoutingSetting).where(ProviderRoutingSetting.model_key == provider_model).values(primary_provider="nexus"))
        assert (await get("/catalog")).json()["items"] == []
        async with pg.begin() as s:
            await s.execute(update(ProviderRoutingSetting).where(ProviderRoutingSetting.model_key == provider_model).values(primary_provider="neironych"))
        q = await post("/generations/quote", body)
        assert q.status_code == 201 and Decimal(q.json()["credits"]) == price
        admission = {"quote_id": q.json()["quote_id"], "request_key": "gpt_candidate_12345678"}
        job = (await post("/generations/admit", admission)).json()
        assert (await post("/generations/admit", admission)).json()["job_id"] == job["job_id"]
        assert await run_once(pg, provider, enabled=True) == "unknown"
        async with pg() as s:
            out = await s.scalar(select(CanonicalSubmissionOutbox))
            cand = out.provider_snapshot.get("candidate")
            slot = out.provider_snapshot["candidate_slot"]
            if scenario in ("lost", "url"):
                assert cand is None
            else:
                assert cand == {"sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)}
                assert (private_root / slot / cand["sha256"]).read_bytes() == content
            assert not list(public_root.rglob("*"))
            assert (await client.get(f"/static/upload/generated/canonical-gpt/{slot}/{hashlib.sha256(content).hexdigest()[:32]}.png")).status_code == 404
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal(3) - price
        pending = (await get("/generations/" + job["job_id"])).json()
        assert pending["status"] == "processing" and pending["media_path"] is None and pending["work_id"] is None
        assert (await get("/generations/" + job["job_id"] + "/media")).status_code == 404
        for tag in ("missing", "wrong-key", "wrong-model", "wrong-tier", "wrong-aspect", "pending", "timeout", "missing-cost", "zero-cost", "over-cost", "bad-cost", "wrong-id"):
            current = tag
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
            assert len(attempts) == 1 and len(upstream) == 1
            assert not list(public_root.rglob("*"))
        if scenario == "corrupt":
            (private_root / slot / cand["sha256"]).write_bytes(b"corrupt")
            current = "cache-wrong"
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
            assert not list(public_root.rglob("*"))
            async with pg() as s:
                assert (await s.scalar(select(CanonicalSubmissionOutbox))).provider_snapshot["candidate"] == cand
            current = "cache-error"
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
        elif scenario == "lost":
            current = "cache-error"
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
        current = "done"
        await due()
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "done"
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "idle"
        done = (await get("/generations/" + job["job_id"])).json()
        assert done["status"] == "done" and Decimal(done["credits"]) == price
        result = await get(done["media_path"].removeprefix(prefix))
        assert result.status_code == 200 and result.content == content
        assert (await get(done["media_path"].removeprefix(prefix), 102)).status_code == 404
        assert len(upstream) == 1 and all(a == attempts[0] for a in attempts)
        if scenario in ("candidate", "url"):
            assert len(attempts) == 1
        async with pg() as s:
            out = await s.scalar(select(CanonicalSubmissionOutbox))
            assert out.provider_snapshot["charge_receipt"] == {"reserve_tier": "4K", "partner_price_rub": "4.00", "actual_charge_rub": "3.50"}
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal(3) - price
            gen = await s.get(Generation, int(done["work_id"]))
            assert gen.gen_type == GenerationType.image and Decimal(str(gen.credits_spent)) == price
            ledger = (await s.scalars(select(CreditLedgerEntry))).all()
            assert [Decimal(str(x.delta)) for x in ledger] == [-price]
        q2 = (await post("/generations/quote", body | {"prompt": "refuse"})).json()
        job2 = (await post("/generations/admit", {"quote_id": q2["quote_id"], "request_key": "gpt_refusal_12345678"})).json()
        assert await run_once(pg, provider, enabled=True) == "failed"
        assert (await get("/generations/" + job2["job_id"])).json()["status"] == "failed"
        assert len(upstream) == 1
        async with pg() as s:
            assert Decimal(str((await s.get(User, 1)).credits)) == Decimal(3) - price
            ledger = (await s.scalars(select(CreditLedgerEntry).order_by(CreditLedgerEntry.id))).all()
            assert [Decimal(str(x.delta)) for x in ledger] == [-price, -price, price]
