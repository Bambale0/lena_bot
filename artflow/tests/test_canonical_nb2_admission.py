"""Real PG-only tests. Synthetic account link, no external traffic."""

import asyncio
import importlib
import os
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.canonical_generation import AdmissionError, admit_in, quote_in, settle_feed_payout_in
from db.canonical_generation_models import CanonicalAdmission, CanonicalSubmissionOutbox
from db.models import (
    Base,
    CreditLedgerEntry,
    FeedRemixPayout,
    Generation,
    GenerationStatus,
    GenerationType,
    ImageSession,
    ModelCost,
    PlatformIdentity,
    ProviderRoutingSetting,
    User,
)


@pytest_asyncio.fixture
async def pg():
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Ephemeral PostgreSQL required")
    dsn = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = "canonical_" + uuid.uuid4().hex
    admin = create_async_engine(dsn)
    async with admin.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(dsn, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:

            def install(sync_conn):
                Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        t
                        for t in Base.metadata.sorted_tables
                        if not t.name.startswith("canonical_generation_")
                    ],
                )
                migration = importlib.import_module(
                    "db.migrations.versions.066_canonical_generation"
                )
                with Operations.context(MigrationContext.configure(sync_conn)):
                    migration.upgrade()
                    importlib.import_module("db.migrations.versions.070_canonical_video_precision").upgrade()

            await conn.run_sync(install)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as s:
            users = [
                User(tg_id=1, credits=3.0, referral_code="test1"),
                User(tg_id=2, credits=3.0, referral_code="test2"),
            ]
            s.add_all(users)
            await s.flush()
            for user, subject in zip(users, (101, 102)):
                s.add(
                    PlatformIdentity(
                        id=str(uuid.uuid4()), platform="max", subject=subject, user_id=user.id
                    )
                )
            s.add(
                ModelCost(
                    model_key="nano-banana-2",
                    display_name="NB2",
                    gen_type=GenerationType.image,
                    credits=2.0,
                    is_active=True,
                )
            )
            s.add(ProviderRoutingSetting(model_key="nano-banana-2", primary_provider="neironych"))
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


async def _quote(pg, subject=101, prompt="A red ball"):
    async with pg.begin() as s:
        return (await quote_in(s, subject=subject, prompt=prompt, enabled=True)).id


async def _admit(pg, quote, key="key_1234567890123456", subject=101):
    async with pg.begin() as s:
        return (
            await admit_in(s, subject=subject, quote_id=quote, request_key=key, enabled=True)
        ).generation_id


async def _counts(pg):
    async with pg() as s:
        return [
            await s.scalar(select(func.count()).select_from(t))
            for t in (
                Generation,
                ImageSession,
                CanonicalAdmission,
                CanonicalSubmissionOutbox,
                CreditLedgerEntry,
            )
        ]


@pytest.mark.asyncio
async def test_concurrent_duplicate_lost_response_and_cross_owner(pg):
    q = await _quote(pg)
    jobs = await asyncio.gather(*[_admit(pg, q) for _ in range(8)])
    assert len(set(jobs)) == 1 and await _counts(pg) == [1] * 5
    assert await _admit(pg, q) == jobs[0]
    with pytest.raises(AdmissionError):
        await _admit(pg, q, subject=102)
    with pytest.raises(AdmissionError):
        await _admit(pg, q, key="different_1234567890")
    async with pg() as s:
        assert await s.scalar(select(User.credits).where(User.tg_id == 1)) == 1.0
        out = await s.scalar(select(CanonicalSubmissionOutbox))
        assert out.state == "held" and out.payload["payload"]["model"] == "nano-banana-2"
        assert out.payload["refs"] == [] and out.payload["payload"]["resolution"] == "1k"


@pytest.mark.asyncio
async def test_divergent_funds_requote_rollback_and_disabled(pg):
    with pytest.raises(AdmissionError):
        async with pg.begin() as s:
            await quote_in(s, subject=101, prompt="test")
    q1, q2 = await _quote(pg), await _quote(pg, prompt="Second")
    with pytest.raises(RuntimeError):
        async with pg.begin() as s:
            await admit_in(
                s, subject=101, quote_id=q1, request_key="rollback_1234567890", enabled=True
            )
            raise RuntimeError("crash before commit")
    assert await _counts(pg) == [0] * 5
    await _admit(pg, q1)
    with pytest.raises(AdmissionError):
        await _admit(pg, q2, key="second_123456789012")
    assert await _counts(pg) == [1] * 5
    q = await _quote(pg, subject=102)
    async with pg.begin() as s:
        await s.execute(update(ModelCost).values(credits=1.5))
    with pytest.raises(AdmissionError):
        await _admit(pg, q, subject=102)
    assert await _counts(pg) == [1] * 5


@pytest.mark.asyncio
async def test_fixed_direct_source_payout_atomic_rollback_and_replay(pg, monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "FEED_REMIX_REWARD_RUB", 5.0)
    async with pg.begin() as s:
        owner = await s.scalar(select(User).where(User.tg_id == 1))
        reader = await s.scalar(select(User).where(User.tg_id == 2))
        source = Generation(
            user_id=owner.id,
            model="nano-banana-2",
            gen_type=GenerationType.image,
            prompt="public",
            status=GenerationStatus.done,
            result_url="https://test.invalid/source",
            credits_spent=2,
            is_public_feed=True,
        )
        s.add(source)
        await s.flush()
        child = Generation(
            user_id=reader.id,
            model=source.model,
            gen_type=GenerationType.image,
            prompt="repeat",
            status=GenerationStatus.processing,
            credits_spent=2,
            source_feed_gen_id=source.id,
        )
        s.add(child)
        await s.flush()
        gid = child.id
    with pytest.raises(RuntimeError):
        async with pg.begin() as s:
            child = await s.get(Generation, gid)
            child.status = GenerationStatus.done
            child.result_url = "https://test.invalid/result"
            await s.flush()
            assert await settle_feed_payout_in(s, generation_id=gid) == Decimal("5.00")
            raise RuntimeError("crash")
    async with pg.begin() as s:
        child = await s.get(Generation, gid)
        assert child.status == GenerationStatus.processing
        assert await s.scalar(select(func.count()).select_from(FeedRemixPayout)) == 0
        assert await settle_feed_payout_in(s, generation_id=gid) == 0
        child.status = GenerationStatus.done
        child.result_url = "https://test.invalid/result"
        await s.flush()
        assert await settle_feed_payout_in(s, generation_id=gid) == Decimal("5.00")
    async with pg.begin() as s:
        assert await settle_feed_payout_in(s, generation_id=gid) == 0
        assert await s.scalar(select(User.referral_balance).where(User.tg_id == 1)) == 5.0
        assert await s.scalar(select(func.count()).select_from(FeedRemixPayout)) == 1


@pytest.mark.asyncio
async def test_two_distinct_paid_attempts_cannot_overspend(pg):
    q1, q2 = await _quote(pg), await _quote(pg, prompt="Another")
    results = await asyncio.gather(
        _admit(pg, q1, key="first_123456789012"),
        _admit(pg, q2, key="second_123456789012"),
        return_exceptions=True,
    )
    assert sum(isinstance(x, int) for x in results) == 1
    assert sum(isinstance(x, AdmissionError) for x in results) == 1
    assert await _counts(pg) == [1] * 5
    with pytest.raises(AdmissionError):
        await _admit(
            pg,
            q2 if isinstance(results[0], int) else q1,
            key="first_123456789012" if isinstance(results[0], int) else "second_123456789012",
        )


@pytest.mark.asyncio
async def test_no_payout_self_free_failure_or_unattributed(pg):
    async with pg.begin() as s:
        owner = await s.scalar(select(User).where(User.tg_id == 1))
        reader = await s.scalar(select(User).where(User.tg_id == 2))
        source = Generation(
            user_id=owner.id,
            model="nano-banana-2",
            gen_type=GenerationType.image,
            prompt="public",
            status=GenerationStatus.done,
            result_url="https://test.invalid/source",
            credits_spent=2,
            is_public_feed=True,
        )
        s.add(source)
        await s.flush()
        for uid, credits, status, source_id in [
            (owner.id, 2, GenerationStatus.done, source.id),
            (reader.id, 0, GenerationStatus.done, source.id),
            (reader.id, 2, GenerationStatus.failed, source.id),
            (reader.id, 2, GenerationStatus.done, None),
        ]:
            child = Generation(
                user_id=uid,
                model=source.model,
                gen_type=GenerationType.image,
                prompt="test",
                status=status,
                result_url="https://test.invalid/result",
                credits_spent=credits,
                source_feed_gen_id=source_id,
            )
            s.add(child)
            await s.flush()
            assert await settle_feed_payout_in(s, generation_id=child.id) == 0
        assert await s.scalar(select(func.count()).select_from(FeedRemixPayout)) == 0
        assert await s.scalar(select(User.referral_balance).where(User.id == owner.id)) == 0.0


@pytest.mark.asyncio
async def test_worker_lost_submit_response_never_resubmits_and_signed_read(
    pg, monkeypatch, tmp_path
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from PIL import Image
    from pydantic import SecretStr
    from test_internal_identity import SECRET, headers

    from api import internal_generation_read, internal_identity, public_files
    from api.miniapp_routes import _reconcile_generation_status
    from db.canonical_generation_worker import Outcome, run_once
    from db.session import get_session

    q = await _quote(pg)
    gid = await _admit(pg, q)
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity.settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(
        internal_identity.settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example"
    )
    Image.new("RGB", (2, 2), (255, 0, 0)).save(tmp_path / "result.png")
    url = public_files.public_upload_url("result.png")

    class Fake:
        post = 0
        reads = 0

        def prepare(self, payload, request_id):
            return {"request_id": request_id, "payload": payload}

        async def submit(self, claim):
            self.post += 1
            async with pg() as s:
                out = await s.get(CanonicalSubmissionOutbox, claim.admission_id)
                assert (
                    out.state == "submitting"
                    and out.provider_snapshot["request_id"] == claim.request_id
                )
            raise TimeoutError("acceptance unknown")

        async def observe(self, claim):
            self.reads += 1
            assert claim.snapshot["request_id"] == claim.request_id
            return Outcome("unknown") if self.reads == 1 else Outcome("done", url)

    fake = Fake()
    assert await run_once(pg, fake) == "disabled"
    # Common legacy status poll must not make any provider requests or refund.
    async with pg.begin() as s:
        gen = await s.get(Generation, gid)
        assert await _reconcile_generation_status(s, gen) is gen
        assert gen.status == GenerationStatus.pending
    states = await asyncio.gather(*[run_once(pg, fake, enabled=True) for _ in range(5)])
    assert sorted(states) == ["idle"] * 4 + ["unknown"]
    assert fake.post == 1
    assert await run_once(pg, fake, enabled=True) == "idle"
    assert await run_once(pg, fake, enabled=True, reconcile=True) == "idle"

    async def due():
        from datetime import datetime, timezone

        async with pg.begin() as s:
            await s.execute(
                update(CanonicalSubmissionOutbox).values(
                    next_reconcile_at=datetime.now(timezone.utc)
                )
            )

    await due()
    assert await run_once(pg, fake, enabled=True, reconcile=True) == "unknown"
    assert await run_once(pg, fake, enabled=True, reconcile=True) == "idle"
    await due()
    assert await run_once(pg, fake, enabled=True, reconcile=True) == "done"
    assert fake.post == 1 and fake.reads == 2
    assert await run_once(pg, fake, enabled=True, reconcile=True) == "idle"
    async with pg() as s:
        receipt = await s.scalar(select(CanonicalAdmission))
        image = await s.scalar(select(ImageSession))
        assert image.last_generation_id == gid and image.last_result_url == url
        assert await s.scalar(select(User.credits).where(User.tg_id == 1)) == 1.0
        rid = receipt.id
    monkeypatch.setattr(internal_identity.settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(internal_identity.settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
    monkeypatch.setattr(
        internal_identity.settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102]
    )
    monkeypatch.setattr(
        internal_identity.settings,
        "APIX_INTERNAL_MAX_KEYS",
        {"sandbox": SecretStr(SECRET.decode())},
    )
    app = FastAPI()
    app.include_router(internal_generation_read.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    path = "/internal/v1/generations/" + rid
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test.example"
    ) as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=headers("GET", path, actor=102))).status_code == 404
        response = await client.get(path, headers=headers("GET", path))
        assert response.status_code == 200 and response.json()["status"] == "done"
        assert response.json()["work_id"] == str(gid)
        assert set(response.json()) == {
            "job_id",
            "work_id",
            "status",
            "model",
            "credits",
            "media_path",
            "recovery_required",
        }
        media = path + "/media"
        assert (
            await client.get(media, headers=headers("GET", media, actor=102))
        ).status_code == 404
        content = await client.get(media, headers=headers("GET", media))
        assert (
            content.status_code == 200 and content.content == (tmp_path / "result.png").read_bytes()
        )


@pytest.mark.asyncio
async def test_definite_failure_refunds_once(pg):
    from db.canonical_generation_worker import Outcome, run_once

    await _admit(pg, await _quote(pg))

    class Fake:
        calls = 0

        def prepare(self, payload, request_id):
            return {"request_id": request_id}

        async def submit(self, claim):
            self.calls += 1
            return Outcome("failed")

        async def observe(self, claim):
            raise AssertionError("Terminal job not observed")

    fake = Fake()
    assert await run_once(pg, fake, enabled=True) == "failed"
    assert await run_once(pg, fake, enabled=True) == "idle"
    assert await run_once(pg, fake, enabled=True, reconcile=True) == "idle"
    assert fake.calls == 1
    async with pg() as s:
        assert await s.scalar(select(User.credits).where(User.tg_id == 1)) == 3.0
        assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 2
        assert await s.scalar(select(Generation.status)) == GenerationStatus.failed


@pytest.mark.asyncio
async def test_signed_quote_admit_replay_cross_actor_balance_and_gates(pg, monkeypatch):
    import json

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from pydantic import SecretStr
    from test_internal_identity import SECRET, headers

    from api import internal_generation_read, internal_identity
    from db.session import get_session

    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", False)
    monkeypatch.setattr(
        settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [101, 102]}
    )
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", ["nano-banana-2"])
    app = FastAPI()
    app.include_router(internal_generation_read.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    path = "/internal/v1/generations"
    data = {
        "model": "nano-banana-2",
        "prompt": "an apple",
        "quality": "1K",
        "aspect_ratio": "1:1",
        "count": 1,
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test.example"
    ) as client:

        async def post(subpath, body, actor=101):
            raw = json.dumps(body).encode()
            target = path + subpath
            return await client.post(
                target, content=raw, headers=headers("POST", target, actor=actor, body=raw)
            )

        assert (await post("/quote", data)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
        assert (await post("/quote", data)).status_code == 503
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)
        assert (await post("/quote", data | {"user_id": 2})).status_code == 422
        assert (await post("/quote", data | {"count": True})).status_code == 422
        assert (await post("/quote", data | {"reference_ids": ["foreign"]})).status_code == 422
        assert (await post("/quote", data, actor=999)).status_code == 404
        q = await post("/quote", data)
        assert q.status_code == 201 and Decimal(q.json()["credits"]) == 2
        payload = {"quote_id": q.json()["quote_id"], "request_key": "canonical_1234567890"}
        assert (await post("/admit", payload, actor=102)).status_code == 404
        results = await asyncio.gather(*[post("/admit", payload) for _ in range(4)])
        assert all(r.status_code == 202 for r in results)
        job = results[0].json()["job_id"]
        assert all(r.json()["work_id"] is None for r in results)
        assert {r.json()["job_id"] for r in results} == {job}
        req = path + "/by-request/" + payload["request_key"]
        assert (await client.get(req, headers=headers("GET", req))).json()["job_id"] == job
        assert (await client.get(req, headers=headers("GET", req, actor=102))).status_code == 404
        another = await post("/quote", data)
        assert (
            await post(
                "/admit",
                {"quote_id": another.json()["quote_id"], "request_key": "different_1234567890"},
            )
        ).status_code == 402
        new = await post("/quote", data, actor=102)
        async with pg.begin() as s:
            await s.execute(update(ModelCost).values(credits=1.5))
        assert (
            await post(
                "/admit",
                {"quote_id": new.json()["quote_id"], "request_key": "changed_123456789012"},
                actor=102,
            )
        ).status_code == 409
        assert await _counts(pg) == [1] * 5


@pytest.mark.asyncio
async def test_decimal_fractional_debits_and_refund_restore_snapshot(pg):
    from db.canonical_generation_worker import Outcome, run_once

    async with pg.begin() as s:
        await s.execute(update(User).where(User.tg_id == 1).values(credits=0.3))
        await s.execute(update(ModelCost).values(credits=0.1))
    first = await _quote(pg)
    await _admit(pg, first, key="fraction_1234567890")
    async with pg.begin() as s:
        assert Decimal(str(await s.scalar(select(User.credits).where(User.tg_id == 1)))) == Decimal(
            "0.2"
        )
        await s.execute(update(ModelCost).values(credits=0.2))
    second = await _quote(pg)
    await _admit(pg, second, key="fraction2_123456789")
    async with pg() as s:
        assert Decimal(str(await s.scalar(select(User.credits).where(User.tg_id == 1)))) == 0
    q = await _quote(pg)
    with pytest.raises(AdmissionError):
        await _admit(pg, q, key="insufficient_123456")
    assert await _counts(pg) == [2] * 5

    class Fail:
        def prepare(self, payload, request_id):
            return {"request_id": request_id}

        async def submit(self, claim):
            return Outcome("failed")

        async def observe(self, claim):
            raise AssertionError

    assert await run_once(pg, Fail(), enabled=True) == "failed"
    assert await run_once(pg, Fail(), enabled=True) == "failed"
    async with pg() as s:
        assert Decimal(str(await s.scalar(select(User.credits).where(User.tg_id == 1)))) == Decimal(
            "0.3"
        )
        assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 4
