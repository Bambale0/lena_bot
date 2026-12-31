"""Actual signed PG repeat with fake provider only, no external traffic."""
import asyncio
import hashlib
import importlib
import json
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from test_canonical_nb2_admission import pg  # noqa: F401
from test_internal_identity import SECRET, headers

from api import internal_feed_repeat, internal_generation_read, internal_identity, public_files
from api.neironych_image_adapter import encode_task_id
from api.neironych_nano2 import SNAPSHOT_KEY, build_payload
from db.canonical_feed import CanonicalFeedRevision  # noqa: F401
from db.canonical_generation import settle_feed_payout_in
from db.canonical_generation_models import CanonicalAdmission, CanonicalSubmissionOutbox
from db.canonical_generation_worker import Outcome, run_once
from db.models import (
    FeedRemixPayout,
    Generation,
    GenerationStatus,
    GenerationType,
    ImageSession,
    User,
)
from db.session import get_session


@pytest.fixture(autouse=True)
def require_ephemeral_db():
    import os

    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Repeat tests require a dedicated loopback DB")


@pytest.mark.asyncio
async def test_signed_repeat_revocation_idempotency_and_fixed_payout(pg, monkeypatch, tmp_path):  # noqa: F811
    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_REPEAT_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102, 999])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", ["nano-banana-2", "nano-banana-3"])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [101, 102, 999]})
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    monkeypatch.setattr(settings, "FEED_REMIX_REWARD_RUB", 5.0)
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    Image.new("RGB", (4, 4), "red").save(tmp_path / "source.png")
    Image.new("RGB", (4, 4), "blue").save(tmp_path / "result.png")
    source_url = public_files.public_upload_url("source.png")
    result_url = public_files.public_upload_url("result.png")
    prompt = "PRIVATE source prompt NEVER expose"
    payload = build_payload(prompt=prompt, image_urls=[], aspect_ratio="1:1", quality="1K")
    body_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    request_id = str(uuid4())
    saved = {"version": 1, "request_id": request_id, "model_key": "nano-banana-2",
             "endpoint": "generations", "body_json": body_json,
             "body_sha256": hashlib.sha256(body_json.encode()).hexdigest()}
    async with pg.begin() as s:
        conn = await s.connection()
        await conn.execute(text("DROP TABLE IF EXISTS canonical_feed_revisions"))
        migration = importlib.import_module("db.migrations.versions.067_canonical_feed")

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()

        await conn.run_sync(upgrade)
        owner = await s.scalar(select(User).where(User.tg_id == 1))
        reader = await s.scalar(select(User).where(User.tg_id == 2))
        source = Generation(user_id=owner.id, model="nano-banana-2", gen_type=GenerationType.image,
                            prompt=prompt, status=GenerationStatus.done, result_url=source_url,
                            is_public_feed=True, task_id=encode_task_id(request_id),
                            input_params=json.dumps({SNAPSHOT_KEY: saved, "reference_images": []}))
        s.add(source)
        await s.flush()
        source_id = source.id
        # A derived row cannot become another canonical recipe even if a legacy
        # route published it; a raw source without durable proof also fails.
        derived = Generation(user_id=owner.id, model=source.model, gen_type=source.gen_type,
                             prompt=prompt, status=GenerationStatus.done, result_url=source_url,
                             is_public_feed=True, source_feed_gen_id=source.id)
        unproven = Generation(user_id=owner.id, model=source.model, gen_type=source.gen_type,
                              prompt=prompt, status=GenerationStatus.done, result_url=source_url,
                              is_public_feed=True)
        s.add_all([derived, unproven])
        await s.flush()
        derived_id, unproven_id, reader_id, owner_id = derived.id, unproven.id, reader.id, owner.id

    app = FastAPI()
    app.include_router(internal_feed_repeat.router)
    app.include_router(internal_generation_read.router)

    async def get_test_session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = get_test_session
    root = f"/internal/v1/feed/{source_id}/repeat"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test.example") as client:
        async def post(path, value, actor=102):
            body = json.dumps(value).encode()
            response = await client.post(path, content=body, headers=headers("POST", path, actor=actor, body=body))
            assert prompt not in response.text and SNAPSHOT_KEY not in response.text
            return response

        async def availability(path=root+"/availability", actor=102):
            return await client.get(path, headers=headers("GET", path, actor=actor))

        assert (await availability()).status_code == 404
        assert (await post(root+"/quote", {"expected_revision": 0})).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_REPEAT_ENABLED", True)
        assert (await availability(actor=999)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS",
                            {"nano-banana-2": [101, 999], "nano-banana-3": [102]})
        assert (await availability()).status_code == 404
        assert (await post(root+"/quote", {"expected_revision": 0})).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [101, 102, 999]})
        assert (await availability()).json() == {"can_repeat": True, "source_revision": 0}
        assert (await availability(actor=101)).json() == {"can_repeat": True, "source_revision": 0}
        assert (await post(root+"/quote", {"expected_revision": 0}, actor=999)).status_code == 404
        assert (await post(root+"/quote", {"expected_revision": 0, "prompt": "forged"})).status_code == 422
        for bad_id in (derived_id, unproven_id):
            assert (await availability(f"/internal/v1/feed/{bad_id}/repeat/availability")).json() == {"can_repeat": False, "source_revision": None}
            assert (await post(f"/internal/v1/feed/{bad_id}/repeat/quote", {"expected_revision": 0})).status_code == 404
        changed = await post(root+"/quote", {"expected_revision": 0})
        async with pg.begin() as s:
            await s.execute(update(Generation).where(Generation.id == source_id).values(prompt="changed"))
        assert (await availability()).json() == {"can_repeat": False, "source_revision": None}
        assert (await post(root+"/admit", {"quote_id": changed.json()["quote_id"],
                                          "request_key": "changed_123456789012"})).status_code == 404
        async with pg.begin() as s:
            await s.execute(update(Generation).where(Generation.id == source_id).values(prompt=prompt))
        stale = await post(root+"/quote", {"expected_revision": 0})
        assert stale.status_code == 201
        stale_q = stale.json()["quote_id"]
        async with pg.begin() as s:
            await s.execute(update(Generation).where(Generation.id == source_id).values(is_public_feed=False))
        assert (await availability()).json() == {"can_repeat": False, "source_revision": None}
        reject = await post(root+"/admit", {"quote_id": stale_q, "request_key": "stale_123456789012"})
        assert reject.status_code == 404
        async with pg.begin() as s:
            await s.execute(update(Generation).where(Generation.id == source_id).values(is_public_feed=True))
        assert (await post(root+"/admit", {"quote_id": stale_q, "request_key": "stale_123456789012"})).status_code == 409
        async with pg() as s:
            assert await s.scalar(select(User.credits).where(User.id == reader_id)) == 3.0
            assert await s.scalar(select(func.count()).select_from(CanonicalAdmission)) == 0
        assert (await availability()).json() == {"can_repeat": True, "source_revision": 2}
        price_changed = await post(root+"/quote", {"expected_revision": 2})
        monkeypatch.setattr(settings, "FEED_REMIX_REWARD_RUB", 9.0)
        assert (await post(root+"/admit", {"quote_id": price_changed.json()["quote_id"],
                                          "request_key": "reward_1234567890123"})).status_code == 409
        fresh = await post(root+"/quote", {"expected_revision": 2})
        from db.canonical_generation_models import CanonicalQuote

        async with pg() as s:
            assert (await s.get(CanonicalQuote, fresh.json()["quote_id"])).payload["repeat"]["reward_rub"] == "9.00"
        monkeypatch.setattr(settings, "FEED_REMIX_REWARD_RUB", 5.0)
        q = await post(root+"/quote", {"expected_revision": 2})
        assert q.status_code == 201 and q.json()["credits"] == "2.000"
        qid = q.json()["quote_id"]
        admission = {"quote_id": qid, "request_key": "repeat_123456789012"}
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS",
                            {"nano-banana-2": [101, 999], "nano-banana-3": [102]})
        assert (await post(root+"/admit", admission)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [101, 102, 999]})
        assert (await post("/internal/v1/generations/admit", admission)).status_code == 404
        assert (await post(root+"/admit", admission, actor=101)).status_code == 404
        responses = await asyncio.gather(*[post(root+"/admit", admission) for _ in range(3)])
        assert all(r.status_code == 202 for r in responses)
        receipt_id = responses[0].json()["job_id"]
        assert {r.json()["job_id"] for r in responses} == {receipt_id}
        async with pg.begin() as s:
            receipt = await s.get(CanonicalAdmission, receipt_id)
            gen = await s.get(Generation, receipt.generation_id)
            image = await s.get(ImageSession, gen.image_session_id)
            assert gen.source_feed_gen_id == source_id and json.loads(gen.input_params)["hidden_prompt"] is True
            assert image.base_prompt is None and image.prompt_provenance is None
            child_id = gen.id
            await s.execute(update(Generation).where(Generation.id == source_id).values(is_public_feed=False))
        assert (await post(root+"/admit", admission)).json()["job_id"] == receipt_id
        assert (await post(root+"/admit", {**admission, "request_key": "different_1234567890"})).status_code == 409

    class Fake:
        posts = 0

        def prepare(self, payload, request_id):
            assert payload["prompt"] == prompt and "images" not in payload
            return {"request_id": request_id}

        async def submit(self, claim):
            self.posts += 1
            return Outcome("done", result_url)

        async def observe(self, claim):
            raise AssertionError("Unexpected reconciliation")

    fake = Fake()
    monkeypatch.setattr(settings, "FEED_REMIX_REWARD_RUB", 9.0)
    assert await run_once(pg, fake, enabled=True) == "done"
    assert await run_once(pg, fake, enabled=True) == "idle"
    assert fake.posts == 1
    async with pg.begin() as s:
        assert await s.scalar(select(User.credits).where(User.id == reader_id)) == 1.0
        assert await s.scalar(select(User.referral_balance).where(User.id == owner_id)) == 5.0
        payout = await s.scalar(select(FeedRemixPayout))
        assert payout.source_generation_id == source_id and payout.amount_rub == 5.0
        assert await settle_feed_payout_in(s, generation_id=child_id) == 0
        assert (await s.get(CanonicalSubmissionOutbox, receipt_id)).state == "done"


@pytest.mark.asyncio
async def test_canonical_original_self_repeat_and_direct_quote_fence(pg, monkeypatch, tmp_path):  # noqa: F811
    from db.canonical_generation import AdmissionError, admit_in, quote_in
    from db.canonical_repeat import quote_repeat_in

    settings = internal_identity.settings
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    Image.new("RGB", (4, 4), "red").save(tmp_path / "source.png")
    url = public_files.public_upload_url("source.png")

    class Fake:
        posts = 0

        def prepare(self, payload, request_id):
            return {"request_id": request_id}

        async def submit(self, claim):
            self.posts += 1
            return Outcome("done", url)

        async def observe(self, claim):
            raise AssertionError("Unexpected reconciliation")

    fake = Fake()
    async with pg.begin() as s:
        await s.execute(update(User).where(User.tg_id == 1).values(credits=5.0))
        original = await quote_in(s, subject=101, prompt="original canonical secret", enabled=True)
        receipt = await admit_in(s, subject=101, quote_id=original.id, request_key="original_1234567890", enabled=True)
        source_id = receipt.generation_id
    assert await run_once(pg, fake, enabled=True) == "done"
    async with pg.begin() as s:
        # Legacy publication is sufficient for the fixture; real trigger is
        # exercised in the signed test above. This test proves canonical recipe.
        await s.execute(update(Generation).where(Generation.id == source_id).values(is_public_feed=True))
        repeat = await quote_repeat_in(s, subject=101, source_id=source_id, expected_revision=0, enabled=True)
        qid = repeat.id
        direct = await quote_in(s, subject=101, prompt="ordinary", enabled=True)
        direct_id = direct.id
    with pytest.raises(AdmissionError, match="Quote unavailable"):
        async with pg.begin() as s:
            await admit_in(s, subject=101, quote_id=direct_id, request_key="bypass_123456789012",
                           enabled=True, repeat_source_id=source_id)
    async with pg.begin() as s:
        row = await admit_in(s, subject=101, quote_id=qid, request_key="self_12345678901234",
                             enabled=True, repeat_source_id=source_id)
        child_id = row.generation_id
    assert await run_once(pg, fake, enabled=True) == "done"
    assert fake.posts == 2  # one original, exactly one self-repeat
    async with pg.begin() as s:
        assert await s.scalar(select(User.credits).where(User.tg_id == 1)) == 1.0
        assert await s.scalar(select(User.referral_balance).where(User.tg_id == 1)) == 0.0
        assert await s.scalar(select(func.count()).select_from(FeedRemixPayout)) == 0
        assert await settle_feed_payout_in(s, generation_id=child_id) == 0
