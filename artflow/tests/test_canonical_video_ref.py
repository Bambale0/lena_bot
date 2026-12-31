"""Actual signed PG/ASGI synthetic reference preparation and one-shot generation."""

import asyncio
import importlib
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from test_canonical_nb2_admission import pg  # noqa:F401
from test_canonical_private_media import chunk_headers, manifest, photo
from test_internal_identity import SECRET, headers

from api import (
    internal_generation_read,
    internal_identity,
    internal_media,
    internal_video_ref,
    public_files,
)
from api.happywan_launch import HAPPYWAN_TARIFF_KEYS
from core.canonical_media_storage import PrivatePhotoStorage
from core.model_pricing import pricing_variant_key
from db.canonical_feed import FeedForbidden, _require_publishable
from db.canonical_generation_models import CanonicalSubmissionOutbox
from db.canonical_generation_worker import run_once
from db.canonical_media import MediaRuntime
from db.canonical_photo_edit import EditStorage
from db.canonical_video_adapter import (
    SEEDANCE_MODEL,
    SEEDANCE_PROVIDER_MODEL,
    SETTINGS,
    VideoOutcome,
)
from db.canonical_video_ref import VideoRefStorage, fake_proof, now, run_preparation_once
from db.canonical_video_ref_models import VideoRefPreparation
from db.canonical_video_ref_worker import VideoRefRuntime, run_video_ref_once
from db.feed_publication import mark_legacy_feed_published
from db.models import CreditLedgerEntry, Generation, GenerationType, ModelCost, User
from db.repository import share_to_feed, share_to_library
from db.session import get_session


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["happywan", SEEDANCE_MODEL])
async def test_signed_video_ref_prepare_quote_admit_recovery(pg, monkeypatch, tmp_path, model):  # noqa:F811
    cfg = internal_identity.settings
    for flag in (
        "APIX_INTERNAL_LINK_ENABLED",
        "APIX_CANONICAL_MEDIA_ENABLED",
        "APIX_CANONICAL_GENERATION_ENABLED",
        "APIX_CANONICAL_GENERATION_WORKER_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED",
    ):
        monkeypatch.setattr(cfg, flag, True)
    for key in (
        "APIX_CANONICAL_MEDIA_MAX_SUBJECTS",
        "APIX_CANONICAL_GENERATION_MAX_SUBJECTS",
        "APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS",
    ):
        monkeypatch.setattr(cfg, key, [101, 102])
    monkeypatch.setattr(cfg, "APIX_CANONICAL_GENERATION_MODEL_KEYS", [model])
    monkeypatch.setattr(cfg, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {model: [101, 102]})
    monkeypatch.setattr(cfg, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(cfg, "NEIRONYCH_API_KEY", "synthetic-only")
    monkeypatch.setattr(cfg, "SEEDANCE_PRIMARY_PROVIDER", "neironych")
    async with pg.begin() as s:
        conn = await s.connection()

        def install(c):
            with Operations.context(MigrationContext.configure(c)):
                importlib.import_module("db.migrations.versions.074_canonical_video_ref").upgrade()

        await conn.run_sync(install)
        keys = (
            HAPPYWAN_TARIFF_KEYS
            if model == "happywan"
            else (pricing_variant_key(model, duration=4, resolution="480p"),)
        )
        for key in keys:
            s.add(
                ModelCost(
                    model_key=key,
                    display_name=key,
                    gen_type=GenerationType.video,
                    credits=0.234567,
                    is_active=True,
                )
            )
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    public = tmp_path / "public"
    public.mkdir()
    monkeypatch.setattr(internal_video_ref, "UPLOAD_ROOT", public)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", public)
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", public)
    monkeypatch.setattr(cfg, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://fixture.invalid")
    monkeypatch.setattr(cfg, "WEB_PUBLIC_URL", "https://fixture.invalid")
    if not shutil.which("ffmpeg"):
        pytest.skip("Synthetic playable result requires ffmpeg")
    fixture = public / "result.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:r=24",
            "-t",
            "4",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(fixture),
        ],
        check=True,
    )
    media = MediaRuntime(
        PrivatePhotoStorage(private, max_pixels=1000000, min_free_bytes=0),
        chunk_bytes=1024,
        max_object_bytes=16384,
        max_active_owner=10,
        max_active_global=20,
        max_reserved_bytes=100000,
        max_owner_bytes=50000,
        ttl_seconds=900,
        chunk_timeout_seconds=30,
    )
    original = photo()

    class Prep:
        submitted = 0
        observed = 0

        async def prepare(self, pid, descriptor, product, file):
            self.submitted += 1
            assert product == model and file.read() == original
            self.receipt = fake_proof(pid, descriptor, product, now() + timedelta(hours=4))
            raise TimeoutError("synthetic response lost")

        async def observe(self, pid, descriptor, product):
            self.observed += 1
            assert (
                self.receipt["preparation_id"] == pid
                and self.receipt["sha256"] == descriptor["sha256"]
            )
            return self.receipt

    class Provider:
        submitted = 0
        observed = 0

        async def submit(self, claim):
            self.submitted += 1
            self.claim = claim
            body = claim.snapshot["body"]
            assert (
                body["model"] == (SEEDANCE_PROVIDER_MODEL if model == SEEDANCE_MODEL else model)
                and body["prompt"] == "Move @Image 1"
            )
            assert body["reference_images"] == [{"url": prep.receipt["verified_read_url"]}]
            assert body["duration"] == 4 and body["generate_audio"] is False
            assert body.get("omni_reference_task_type") == (
                "reference" if model == SEEDANCE_MODEL else None
            )
            raise TimeoutError("synthetic provider response lost")

        async def observe(self, claim):
            self.observed += 1
            assert claim == self.claim
            return VideoOutcome("done", public_files.public_upload_url("result.mp4"), 4)

    prep = Prep()
    provider = Provider()
    runtime = VideoRefRuntime(
        VideoRefStorage(EditStorage(media, max_total_ref_bytes=12000), prep, timedelta(hours=3)),
        provider,
    )
    app = FastAPI()
    for router in (
        internal_media.router,
        internal_video_ref.router,
        internal_generation_read.router,
    ):
        app.include_router(router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[internal_media.get_media_runtime] = lambda: media
    base = "/internal/v1/generations/video-ref"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://fixture.invalid"
    ) as c:

        async def req(method, path, body=None, actor=101):
            data = json.dumps(body).encode() if body is not None else b""
            return await c.request(
                method, path, content=data, headers=headers(method, path, actor=actor, body=data)
            )

        transfer = await req("POST", "/internal/v1/media/uploads", manifest(original))
        assert transfer.status_code == 201, transfer.text
        root = "/internal/v1/media/uploads/" + transfer.json()["upload_id"]
        for i in range((len(original) + 1023) // 1024):
            part = original[i * 1024 : (i + 1) * 1024]
            path = f"{root}/chunks/{i}"
            response = await c.put(path, content=part, headers=chunk_headers(path, part))
            assert response.status_code == 200, response.text
        commit = await req("POST", root + "/commit")
        assert commit.status_code == 200, commit.text
        media_id = commit.json()["media"]["media_id"]
        body = {"model": model, "media_id": media_id, "request_key": uuid4().hex}
        assert (await req("POST", base + "/preparations", body)).status_code == 503
        app.dependency_overrides[internal_video_ref.get_video_ref_runtime] = lambda: runtime
        assert (await req("POST", base + "/preparations", body, actor=102)).status_code == 404
        assert (
            await req("POST", base + "/preparations", {**body, "url": "https://example.invalid"})
        ).status_code == 422
        pending = await req("POST", base + "/preparations", body)
        assert pending.status_code == 202, pending.text
        pid = pending.json()["preparation_id"]
        path = base + "/preparations/" + pid
        assert pending.json()["state"] == "pending"
        assert (await req("POST", base + "/preparations", body)).json() == pending.json()
        assert (
            await req("GET", base + "/preparations/by-request/" + body["request_key"])
        ).json() == pending.json()
        assert (await req("GET", path, actor=102)).status_code == 404
        assert (
            await req("POST", base + "/preparations", {**body, "request_key": uuid4().hex})
        ).status_code == 409
        qbody = {
            "model": model,
            "media_id": media_id,
            "preparation_id": pid,
            "prompt": "Move @Image 1",
            **SETTINGS,
        }
        assert (await req("POST", base + "/quote", qbody)).status_code == 404
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "held"
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "idle"
        assert (await req("GET", path)).json()["recovery_required"] is True
        assert (
            await run_preparation_once(pg, runtime.storage, enabled=True, reconcile=True)
            == "prepared"
        )
        assert prep.submitted == prep.observed == 1
        view = (await req("GET", path)).json()
        assert view["state"] == "prepared" and "url" not in json.dumps(view)
        for prompt in ("Move", "Move @Image 2", "Move @Image 1 @Audio 1", "Move @Image 1 Image2"):
            assert (
                await req("POST", base + "/quote", {**qbody, "prompt": prompt})
            ).status_code == 422
        assert (await req("POST", base + "/quote", qbody, actor=102)).status_code == 404
        quote = await req("POST", base + "/quote", qbody)
        assert quote.status_code == 201, quote.text
        assert quote.json()["credits"] == "0.938268"
        admit = {"quote_id": quote.json()["quote_id"], "request_key": uuid4().hex}
        assert (await req("POST", "/internal/v1/generations/admit", admit)).status_code == 404
        # The same exact accepted receipt must be recovered, no duplicate debit.
        replies = await asyncio.gather(*[req("POST", base + "/admit", admit) for _ in range(2)])
        assert all(r.status_code == 202 for r in replies), [r.text for r in replies]
        job_id = replies[0].json()["job_id"]
        assert replies[1].json()["job_id"] == job_id
        assert (await req("POST", path + "/cancel", {})).status_code == 409
        assert (await req("POST", base + "/quote", qbody)).status_code == 409
        assert await run_once(pg, None, enabled=True) == "idle"
        assert await run_video_ref_once(pg, runtime, enabled=True) == "unknown"
        assert await run_video_ref_once(pg, runtime, enabled=True) == "idle"
        async with pg.begin() as s:
            await s.execute(
                update(CanonicalSubmissionOutbox).values(
                    next_reconcile_at=datetime.now(timezone.utc)
                )
            )
        assert await run_video_ref_once(pg, runtime, enabled=True, reconcile=True) == "done"
        assert provider.submitted == provider.observed == 1
        result = (await req("GET", "/internal/v1/generations/" + job_id)).json()
        assert result["status"] == "done" and result["actual_credits"] == "0.938268"
        wire = provider.claim.snapshot["body"]
        assert wire["model"] == (SEEDANCE_PROVIDER_MODEL if model == SEEDANCE_MODEL else model)
        assert wire["reference_images"] == [{"url": prep.receipt["verified_read_url"]}]
        assert wire.get("omni_reference_task_type") == (
            "reference" if model == SEEDANCE_MODEL else None
        )
        assert (
            await req("GET", "/internal/v1/generations/" + job_id, actor=102)
        ).status_code == 404
        result_media = await req("GET", result["media_path"])
        assert result_media.status_code == 200 and result_media.content == fixture.read_bytes()
        assert (await req("GET", result["media_path"], actor=102)).status_code == 404
        async with pg() as s:
            assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 1
            gen = await s.scalar(select(Generation))
            assert (
                "fixture.invalid" not in gen.input_params
                and json.loads(gen.input_params)["hidden_prompt"]
            )
            assert (await s.get(User, 1)).credits == 2.061732
            gen_id = gen.id
            with pytest.raises(FeedForbidden):
                _require_publishable(gen)
        async with pg.begin() as s:
            assert not await mark_legacy_feed_published(s, gen_id=gen_id, owner_id=1)
        async with pg() as s:
            assert await share_to_feed(s, gen_id, 1) is None
            assert await share_to_library(s, gen_id, 1) is None
        # explicit cancellation retains source and blocks preparation dispatch.
        cancel = (
            await req("POST", base + "/preparations", {**body, "request_key": uuid4().hex})
        ).json()
        cpath = base + "/preparations/" + cancel["preparation_id"]
        assert (await req("POST", cpath + "/cancel", {})).json()["state"] == "cancelled"
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "idle"
        assert (await req("GET", "/internal/v1/media/" + media_id)).status_code == 200
        expiry = (
            await req("POST", base + "/preparations", {**body, "request_key": uuid4().hex})
        ).json()
        async with pg.begin() as s:
            await s.execute(
                update(VideoRefPreparation)
                .where(VideoRefPreparation.id == expiry["preparation_id"])
                .values(expires_at=now() - timedelta(seconds=1))
            )
        assert (await req("GET", base + "/preparations/" + expiry["preparation_id"])).json()[
            "state"
        ] == "expired"
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "idle"

        # A prepared quote revoked before payment incurs no new ledger entry.
        stale = (
            await req("POST", base + "/preparations", {**body, "request_key": uuid4().hex})
        ).json()
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "held"
        assert (
            await run_preparation_once(pg, runtime.storage, enabled=True, reconcile=True)
            == "prepared"
        )
        qstale = await req(
            "POST", base + "/quote", {**qbody, "preparation_id": stale["preparation_id"]}
        )
        assert qstale.status_code == 201
        async with pg.begin() as s:
            await s.execute(
                update(VideoRefPreparation)
                .where(VideoRefPreparation.id == stale["preparation_id"])
                .values(expires_at=now() - timedelta(seconds=1))
            )
        assert (
            await req(
                "POST",
                base + "/admit",
                {"quote_id": qstale.json()["quote_id"], "request_key": uuid4().hex},
            )
        ).status_code == 410
        async with pg() as s:
            assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 1
        # A paid hold whose proven reference expired before the first POST is refunded once.
        late = (
            await req("POST", base + "/preparations", {**body, "request_key": uuid4().hex})
        ).json()
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "held"
        assert (
            await run_preparation_once(pg, runtime.storage, enabled=True, reconcile=True)
            == "prepared"
        )
        qlate = await req(
            "POST", base + "/quote", {**qbody, "preparation_id": late["preparation_id"]}
        )
        assert qlate.status_code == 201
        late_admit = {"quote_id": qlate.json()["quote_id"], "request_key": uuid4().hex}
        accepted = await req("POST", base + "/admit", late_admit)
        assert accepted.status_code == 202, accepted.text
        async with pg.begin() as s:
            await s.execute(
                update(VideoRefPreparation)
                .where(VideoRefPreparation.id == late["preparation_id"])
                .values(expires_at=now() - timedelta(seconds=1))
            )
        assert await run_video_ref_once(pg, runtime, enabled=True) == "failed"
        assert await run_video_ref_once(pg, runtime, enabled=True) == "idle"
        assert provider.submitted == provider.observed == 1
        assert (await req("POST", base + "/admit", late_admit)).json()["status"] == "failed"
        async with pg() as s:
            assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 3
            assert (await s.get(User, 1)).credits == 2.061732


def test_synthetic_proof_requires_exact_origin_hash_and_ticket_expiry():
    from types import SimpleNamespace

    from db.canonical_generation import AdmissionError
    from db.canonical_video_ref import checked_proof

    row = SimpleNamespace(
        id=str(uuid4()),
        descriptor={
            "media_id": str(uuid4()),
            "sha256": "a" * 64,
            "size_bytes": 23,
            "mime": "image/png",
        },
        model="happywan",
        created_at=now() - timedelta(seconds=1),
    )
    proof = fake_proof(row.id, row.descriptor, row.model, now() + timedelta(hours=3))
    assert checked_proof(row, proof) == proof
    for changes in (
        {"verified_read_url": "https://other.invalid/" + row.id},
        {"sha256": "b" * 64},
        {"model": SEEDANCE_MODEL},
        {"upload_expires_at": (now() - timedelta(seconds=1)).isoformat()},
        {"expires_at": (now() + timedelta(minutes=30)).isoformat()},
    ):
        with pytest.raises(AdmissionError):
            checked_proof(row, {**proof, **changes})
