"""NB2.1 finite variant and durable GET-only recovery with fake transport."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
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
async def test_nb21_signed_variant_claim_lost_response_get_only_and_refund(
    pg, monkeypatch, tmp_path  # noqa:F811
):  # noqa:F811
    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(
        settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", ["nano-banana-2", "nano-banana-2.1"]
    )
    monkeypatch.setattr(
        settings,
        "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS",
        {"nano-banana-2": [101, 102], "nano-banana-2.1": [101]},
    )
    monkeypatch.setattr(settings, "NEIRONYCH_API_BASE_URL", "https://provider.test.invalid")
    monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-canonical-nb21")
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    Image.new("RGB", (4, 3), "red").save(tmp_path / "result.png")
    result_url = public_files.public_upload_url("result.png")
    expected_bytes = (tmp_path / "result.png").read_bytes()
    async with pg.begin() as s:
        s.add(
            ModelCost(
                model_key="nano-banana-2.1",
                display_name="NB21",
                gen_type=GenerationType.image,
                credits=1.5,
                is_active=True,
            )
        )
        s.add(ProviderRoutingSetting(model_key="nano-banana-2.1", primary_provider="neironych"))
    app = FastAPI()
    app.include_router(internal_catalog.router)
    app.include_router(internal_generation_read.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    path = "/internal/v1"
    posts = []
    reads = []

    async def submit(payload, request_id, subdir, **kwargs):
        posts.append((payload, request_id, subdir))
        async with pg() as s:
            out = await s.scalar(
                select(CanonicalSubmissionOutbox).where(
                    CanonicalSubmissionOutbox.state == "submitting"
                )
            )
            assert out.provider_snapshot["request_id"] == request_id
            assert json.loads(out.provider_snapshot["body_json"]) == payload
            assert len(out.provider_snapshot["body_json"]) < 131072
            assert out.provider_snapshot["model_key"] == "nano-banana-2.1"
        if len(posts) == 1:
            raise transport.NeironychImageError("lost response", request_id=request_id)
        raise transport.NeironychImageRejected(
            "definite refusal", status_code=402, request_id=request_id
        )

    states = [
        {"status": "not_found", "result_url": None},
        {"status": "completed", "result_url": None},
        {"status": "completed", "result_url": "https://provider.test.invalid/result"},
    ]

    async def observe(rid, *, expected_model):
        reads.append((rid, expected_model))
        assert rid == posts[0][1] and expected_model == "nano-banana-2.1"
        return states.pop(0)

    async def mirror(url):
        assert url == "https://provider.test.invalid/result"
        return result_url

    monkeypatch.setattr(transport, "_generate_image", submit)
    monkeypatch.setattr(transport, "fetch_nano_banana21_status", observe)
    monkeypatch.setattr(transport, "mirror_verified_nano_banana21_result", mirror)
    provider = NeironychPhotos()

    async def due():
        async with pg.begin() as s:
            await s.execute(
                update(CanonicalSubmissionOutbox)
                .where(CanonicalSubmissionOutbox.state == "unknown")
                .values(next_reconcile_at=datetime.now(timezone.utc))
            )

    async with AsyncClient(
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
        assert [x["model_key"] for x in variants] == ["nano-banana-2", "nano-banana-2.1"]
        assert variants[1] == {
            "model_key": "nano-banana-2.1",
            "provider_model": "nano-banana-2.1",
            "kind": "image",
            "contract_revision": "canonical-nb21-text-1k-1to1-v1",
            "variants": [
                {
                    "mode": "text",
                    "settings": {"quality": "1K", "aspect_ratio": "1:1", "count": 1},
                    "max_prompt_bytes": 16000,
                    "max_prompt_chars": None,
                }
            ],
        }
        assert [x["model_key"] for x in (await get(path + "/catalog", 102)).json()["items"]] == [
            "nano-banana-2"
        ]
        body = {
            "model": "nano-banana-2.1",
            "prompt": "😀" * 4000,
            "quality": "1K",
            "aspect_ratio": "1:1",
            "count": 1,
        }
        assert (await post("/generations/quote", body, 102)).status_code == 503
        q = await post("/generations/quote", body)
        assert (
            q.status_code == 201
            and q.json()["model"] == "nano-banana-2.1"
            and Decimal(q.json()["credits"]) == Decimal("1.5")
        )
        a = await post(
            "/generations/admit",
            {"quote_id": q.json()["quote_id"], "request_key": "nb21_original_12345"},
        )
        assert (
            a.status_code == 202
            and a.json()["model"] == "nano-banana-2.1"
            and a.json()["work_id"] is None
        )
        job = a.json()["job_id"]
        target = path + "/generations/" + job
        assert await run_once(pg, provider, enabled=True) == "unknown"
        assert len(posts) == 1 and posts[0][0]["prompt"] == "😀" * 4000
        assert await run_once(pg, provider, enabled=True) == "idle"
        monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-other-scope")
        await due()
        assert await run_once(pg, provider, enabled=True, reconcile=True) == "unknown"
        assert not reads and len(posts) == 1
        monkeypatch.setattr(settings, "NEIRONYCH_API_KEY", "synthetic-canonical-nb21")
        for expected in ("unknown", "unknown", "done"):
            await due()
            assert await run_once(pg, provider, enabled=True, reconcile=True) == expected
        assert len(posts) == 1 and len(reads) == 3
        status = (await get(target)).json()
        assert status["status"] == "done" and status["work_id"] is not None
        result = await get(status["media_path"])
        assert result.status_code == 200 and result.content == expected_bytes
        assert (await get(status["media_path"], 102)).status_code == 404
        async with pg() as s:
            assert Decimal(
                str(await s.scalar(select(User.credits).where(User.tg_id == 1)))
            ) == Decimal("1.5")
        q2 = await post("/generations/quote", body | {"prompt": "second"})
        a2 = await post(
            "/generations/admit",
            {"quote_id": q2.json()["quote_id"], "request_key": "nb21_refund_1234567"},
        )
        assert a2.status_code == 202
        assert await run_once(pg, provider, enabled=True) == "failed"
        assert await run_once(pg, provider, enabled=True) == "idle"
        async with pg() as s:
            assert Decimal(
                str(await s.scalar(select(User.credits).where(User.tg_id == 1)))
            ) == Decimal("1.5")
            assert len((await s.scalars(select(CreditLedgerEntry))).all()) == 3
            gen = await s.scalar(select(Generation).where(Generation.id == int(status["work_id"])))
            assert gen.model == "nano-banana-2.1"
        q3 = await post("/generations/quote", body | {"prompt": "third"})
        monkeypatch.setattr(
            settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [101, 102]}
        )
        assert (
            await post(
                "/generations/admit",
                {"quote_id": q3.json()["quote_id"], "request_key": "nb21_revoked_123456"},
            )
        ).status_code == 422
        assert await run_once(pg, provider, enabled=True) == "idle"
        assert len(posts) == 2
