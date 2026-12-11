from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import api  # noqa: F401 - initialize existing runtime before DB imports
from api.happywan_launch import HappyWanQuote
from core.happywan_billing import calculate_reserve
from db.happywan_repository import reserve_happywan
from db.models import (
    Base,
    CreditLedgerEntry,
    Generation,
    GenerationType,
    HappyWanFeedRevision,
    HappyWanIntent,
    ModelCost,
    User,
)

RATES = {"happywan": 4, "happywan__resolution=480p": 2, "happywan__resolution=720p": 4,
         "happywan__resolution=1080p": 6}
REQUEST = {"prompt": "A bird in fog", "duration": 3}


@pytest_asyncio.fixture
async def database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(
            sync, tables=[model.__table__ for model in (User, Generation, ModelCost, CreditLedgerEntry, HappyWanIntent, HappyWanFeedRevision)],
        ))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        owner = User(tg_id=70231, referral_code="happywan-test", credits=100)
        session.add(owner)
        session.add_all(ModelCost(model_key=key, credits=credits, gen_type=GenerationType.video,
                                  display_name=key, is_active=True) for key, credits in RATES.items())
        await session.commit()
        owner_id = owner.id
    try:
        yield sessions, owner_id
    finally:
        await engine.dispose()


def quote():
    return HappyWanQuote(calculate_reserve(rate=4, output_seconds=3), "happywan__resolution=720p", ())


@pytest.mark.asyncio
async def test_reserve_and_replay_across_sessions(database):
    sessions, owner = database
    intent_id = str(uuid4())

    async def take(recipe):
        async with sessions() as session:
            gen, fresh = await reserve_happywan(
                session, user_id=owner, intent_id=intent_id, recipe=recipe, quote=quote(),
                confirmed_credits=Decimal("12"), surface="web", max_active_generations=4,
            )
            return gen.id, gen.task_id, fresh

    gen_id, task_id, fresh = await take(REQUEST)
    assert fresh and task_id == "web:happywan-ready:" + intent_id
    assert await take(REQUEST) == (gen_id, task_id, False)
    with pytest.raises(HTTPException) as conflict:
        await take({**REQUEST, "prompt": "another request"})
    assert conflict.value.status_code == 409
    async with sessions() as session:
        assert (await session.get(User, owner)).credits == 88
        for model in (Generation, CreditLedgerEntry, HappyWanIntent):
            assert await session.scalar(select(func.count()).select_from(model)) == 1


@pytest.mark.asyncio
async def test_rate_change_or_partial_book_cannot_move_money(database):
    sessions, owner = database
    async with sessions() as session:
        row = await session.scalar(select(ModelCost).where(ModelCost.model_key == "happywan__resolution=1080p"))
        row.is_active = False
        await session.commit()
        with pytest.raises(HTTPException) as error:
            await reserve_happywan(
                session, user_id=owner, intent_id=str(uuid4()), recipe=REQUEST,
                quote=quote(), confirmed_credits=Decimal("12"), surface="web", max_active_generations=4,
            )
        assert error.value.status_code == 409
        await session.rollback()
        assert (await session.get(User, owner)).credits == 100
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 0


@pytest.mark.asyncio
async def test_ready_job_has_single_paid_transition_and_exact_atomic_refund(database, monkeypatch):
    from unittest.mock import AsyncMock

    from core.happywan_billing import HappyWanBillingError
    from db import repository as repo

    sessions, owner = database
    intent_id = str(uuid4())
    key = str(uuid4())
    monkeypatch.setattr(repo, "_publish_generation_update", AsyncMock())
    monkeypatch.setattr(repo, "mirror_url", AsyncMock(side_effect=lambda url: url))
    async with sessions() as session:
        gen, _ = await reserve_happywan(
            session, user_id=owner, intent_id=intent_id, recipe=REQUEST,
            quote=quote(), confirmed_credits=Decimal("12"), surface="web", max_active_generations=4,
        )
        gen_id, ready = gen.id, gen.task_id
        for expected in [True, False]:
            assert await repo.begin_seedance_submission(
                session, gen_id, key, f"apix-happywan-{gen_id}", "a" * 64,
                product_model="happywan", surface="web", expected_ready_task=ready,
            ) is expected
        assert await repo.bind_seedance_submission_task(session, gen_id, key, "neironych:test-happywan")
        task_id = "web:neironych:test-happywan"
        with pytest.raises(HappyWanBillingError):
            await repo.finish_generation(session, gen_id, "https://api.example/result.mp4",
                                         expected_task_id=task_id)
        await session.rollback()
        settled = await repo.finish_generation(
            session, gen_id, "https://api.example/result.mp4",
            expected_task_id=task_id, happywan_billed_seconds="2.75",
        )
        assert settled.credits_spent == 11
        assert await repo.finish_generation(
            session, gen_id, "https://api.example/result.mp4",
            expected_task_id=task_id, happywan_billed_seconds="2.75",
        ) is None
        assert (await session.get(User, owner)).credits == 89
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 2


@pytest.mark.asyncio
async def test_worker_uses_one_submit_and_binds_provider_identity(database, monkeypatch):
    from unittest.mock import AsyncMock

    from api import happywan_dispatch
    from db import repository as repo

    sessions, owner = database
    monkeypatch.setattr(repo, "_publish_generation_update", AsyncMock())

    async def provider(recipe, *, idempotency_key, submission_context):
        assert recipe == REQUEST
        assert idempotency_key.startswith("apix-happywan-")
        await submission_context.before_submit(idempotency_key, "a" * 64)
        return "demo-job-id"

    request = AsyncMock(side_effect=provider)
    monkeypatch.setattr(happywan_dispatch, "submit_happywan", request)
    async with sessions() as session:
        queued, _ = await reserve_happywan(
            session, user_id=owner, intent_id=str(uuid4()), recipe=REQUEST,
            quote=quote(), confirmed_credits=Decimal("12"), surface="web", max_active_generations=4,
        )
        gen_id = queued.id
        assert await happywan_dispatch.dispatch_ready_happywan(session, queued)
        bound = await repo.get_generation_by_id(session, gen_id)
        assert bound.task_id == "web:neironych:demo-job-id"
        assert not await happywan_dispatch.dispatch_ready_happywan(session, bound)
        request.assert_awaited_once()


@pytest.mark.asyncio
async def test_postgres_concurrent_intents_reserve_once():
    import asyncio
    import os

    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    dsn = os.getenv("APIX_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("APIX_TEST_POSTGRES_URL is required for the row-lock concurrency test")
    endpoint = make_url(dsn)
    if endpoint.host not in {"127.0.0.1", "localhost", "::1"} or endpoint.database != "apix_session_migration_test":
        pytest.fail("Use only the dedicated local CI PostgreSQL")
    schema = "happywan_" + uuid4().hex
    admin = create_async_engine(dsn)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(dsn, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            owner = User(tg_id=70231, referral_code="happywan-concurrent", credits=100)
            session.add(owner)
            session.add_all(ModelCost(model_key=key, credits=credits, gen_type=GenerationType.video,
                                      display_name=key, is_active=True) for key, credits in RATES.items())
            await session.commit()
            user_id = owner.id
        intent_id = str(uuid4())

        async def submit():
            async with sessions() as session:
                gen, fresh = await reserve_happywan(
                    session, user_id=user_id, intent_id=intent_id, recipe=REQUEST,
                    quote=quote(), confirmed_credits=Decimal("12"), surface="web", max_active_generations=4,
                )
                return gen.id, fresh

        first, second = await asyncio.gather(submit(), submit())
        assert first[0] == second[0]
        assert sorted([first[1], second[1]]) == [False, True]
        async with sessions() as session:
            assert (await session.get(User, user_id)).credits == 88
            assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 1
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_curated_grant_guard_runs_before_debit_and_private_prompt_is_sealed(database):
    from unittest.mock import AsyncMock

    from api.miniapp_routes import _gen_out

    sessions, owner = database
    snapshot = {"trend_id": 7, "revision": 3, "publication_assets": {}}
    intent = str(uuid4())
    async with sessions() as session:
        arguments = {
            "user_id": owner, "intent_id": intent, "recipe": REQUEST, "quote": quote(),
            "confirmed_credits": Decimal("12"), "surface": "web", "max_active_generations": 4,
            "curated_receipt": snapshot,
        }
        guard = AsyncMock(side_effect=HTTPException(409, "Publication rights revoked"))
        with pytest.raises(HTTPException) as exception:
            await reserve_happywan(session, **arguments, recheck_curated_grants=guard)
        assert exception.value.status_code == 409
        await session.rollback()
        assert (await session.get(User, owner)).credits == 100
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 0

        guard.side_effect = None
        gen, fresh = await reserve_happywan(session, **arguments, recheck_curated_grants=guard)
        public = _gen_out(gen)
        assert fresh and public.prompt_hidden and not public.prompt
        assert REQUEST["prompt"] not in str(public.model_dump())
        assert (await session.get(User, owner)).credits == 88
        guard.side_effect = HTTPException(409, "Publication rights revoked")
        repeated, fresh = await reserve_happywan(session, **arguments, recheck_curated_grants=guard)
        assert not fresh and repeated.id == gen.id
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 1


@pytest.mark.asyncio
async def test_canary_can_only_debit_explicit_fixture_wallet_once(database, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    from api.happywan_launch import HappyWanQuote
    from core.happywan_canary import CANARY_PROMPT, CANARY_VIDEO_SHA256, CanaryScope
    from db import happywan_repository as canary_repo
    from db.models import HappyWanCanaryUse, Transaction

    sessions, owner_id = database
    trial = uuid4()
    scope = CanaryScope(
        trial_id=trial, owner_id=owner_id, telegram_id=70231, trend_id=1,
        video_sha256=CANARY_VIDEO_SHA256, max_provider_rate_rub=Decimal("3.063125"), expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    monkeypatch.setattr(canary_repo, "active_canary", lambda: scope)
    async with sessions() as session:
        conn = await session.connection()
        await conn.run_sync(lambda sync: Base.metadata.create_all(
            sync, tables=[Transaction.__table__, HappyWanCanaryUse.__table__],
        ))
        row = await session.scalar(select(ModelCost).where(ModelCost.model_key == "happywan"))
        row.is_active = False
        await session.commit()
        intent = str(uuid4())
        recipe = {
            "prompt": CANARY_PROMPT, "scenario": "reference", "duration": 2, "generate_audio": False,
            "resolution": "480p", "video_urls": ["https://example.invalid/synthetic"],
        }
        receipt = {"trend_id": 1, "revision": 1, "publication_assets": {"fixed": CANARY_VIDEO_SHA256}}
        checkout = HappyWanQuote(calculate_reserve(rate=2, output_seconds=2, input_video_seconds=(2,)),
                                "happywan__resolution=480p", (2,))
        args = dict(user_id=owner_id, intent_id=intent, recipe=recipe, quote=checkout,
                    confirmed_credits=Decimal("8"), surface="web", max_active_generations=4,
                    curated_receipt=receipt, recheck_curated_grants=AsyncMock(), canary=scope)
        with pytest.raises(HTTPException) as no_customer_money:
            await reserve_happywan(session, **args)
        assert no_customer_money.value.status_code == 409
        await session.rollback()
        owner = await session.get(User, owner_id)
        assert owner.credits == 100
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 0

        owner.credits = 8
        session.add(CreditLedgerEntry(user_id=owner_id, delta=8, balance_after=8, entry_type="admin_adjustment",
                                     source_type="admin", note=f"happywan-canary:{trial}"))
        await session.commit()
        generation, fresh = await reserve_happywan(session, **args)
        assert fresh and generation.credits_spent == 8
        assert await session.scalar(select(func.count()).select_from(HappyWanCanaryUse)) == 1
        assert (await session.get(User, owner_id)).credits == 0
        repeat, fresh = await reserve_happywan(session, **args)
        assert not fresh and repeat.id == generation.id
        with pytest.raises(HTTPException) as second_paid:
            await reserve_happywan(session, **{**args, "intent_id": str(uuid4())})
        assert second_paid.value.status_code == 409
        await session.rollback()
        assert await session.scalar(select(func.count()).select_from(Generation)) == 1
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 2


@pytest.mark.asyncio
async def test_public_feed_consent_quote_revoke_and_duplicate(database, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    from api import happywan_trend_public as public
    from api.happywan_feed import permissions
    from db.models import GenerationStatus
    monkeypatch.setattr(public, "happywan_is_open", AsyncMock(return_value=True))
    monkeypatch.setattr(public, "_asset_secret", lambda: b"test-only-secret")
    sessions, owner = database
    async with sessions() as session:
        author = await session.get(User, owner)
        reader = User(tg_id=70232, referral_code="reader", credits=100)
        source = Generation(user_id=owner, model="happywan", gen_type=GenerationType.video,
                            status=GenerationStatus.done, prompt="hidden", credits_spent=12,
                            result_url="https://example.test/output", is_public_feed=True,
                            input_params=json.dumps({"happywan_recipe": {**REQUEST, "model": "happywan"}}))
        session.add_all([source, reader])
        await session.commit()
        key = -source.id
        with pytest.raises(HTTPException):
            await public.prepare_happywan_trend(key, session, reader)
        with pytest.raises(HTTPException):
            await permissions(session, source.id, reader, revision=0, consent=True)
        await permissions(session, source.id, author, revision=0, consent=True)
        opened = await public.prepare_happywan_trend(key, session, reader)
        assert "bird" not in str(opened) and reader.credits == 100
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 0
        body = public.CheckoutBody(owner_id=reader.id, revision=1, options={"personalization": "snow"})
        price = await public.quote_happywan_trend(key, body, session, reader)
        assert reader.credits == 100 and price["cost_credits"] == 12
        run = public.ConfirmBody(**body.model_dump(), confirmation=price["confirmation"])
        changed = run.model_copy(update={"options": public.FeedOptions(personalization="rain")})
        with pytest.raises(HTTPException):
            await public.admit_happywan_trend(key, changed, session, reader, surface="web")
        first = await public.admit_happywan_trend(key, run, session, reader, surface="web")
        assert "bird" not in str(first) and "snow" not in str(first)
        job = await session.get(Generation, first["task"]["id"])
        assert job.source_feed_gen_id == source.id and reader.credits == 88
        restored = await public.prepare_happywan_trend(key, session, reader, from_generation=job.id)
        assert restored["options"]["personalization"] == "snow" and "bird" not in str(restored)
        with pytest.raises(HTTPException):
            await public.prepare_happywan_trend(key, session, author, from_generation=job.id)
        second = await public.quote_happywan_trend(key, body, session, reader)
        await permissions(session, source.id, author, revision=1, consent=False)
        stale = run.model_copy(update={"confirmation": second["confirmation"]})
        with pytest.raises(HTTPException):
            await public.admit_happywan_trend(key, stale, session, reader, surface="web")
        replay = await public.admit_happywan_trend(key, run, session, reader, surface="web")
        assert replay["replayed"] and replay["task"]["id"] == job.id and reader.credits == 88
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 1


@pytest.mark.asyncio
async def test_fixed_video_bound_to_feed_revision_and_real_quote(database, monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import happywan_curated_checkout as checkout
    from api import happywan_feed as feed
    from api.happywan_trend_media import NewPublicationAsset
    from api.media_gateway import MediaKind, MediaProbe
    from db import repository
    from db.models import GenerationStatus

    sessions, owner = database
    async with sessions() as session:
        author = await session.get(User, owner)
        raw = {**REQUEST, "model": "happywan", "scenario": "reference",
               "video_urls": ["https://private.example/never-import"]}
        source = Generation(user_id=owner, model="happywan", gen_type=GenerationType.video,
                            status=GenerationStatus.done, prompt="hidden", credits_spent=12,
                            result_url="https://example.test/output", is_public_feed=True,
                            input_params=json.dumps({"happywan_recipe": raw}))
        session.add(source)
        await session.commit()
        asset = NewPublicationAsset(str(uuid4()), MediaKind.VIDEO, "a" * 64, 10, "video/mp4")
        stage = AsyncMock(return_value=asset)
        monkeypatch.setattr(feed, "stage_new_publication_asset", stage)
        file = SimpleNamespace(filename="public.mp4", read=AsyncMock(return_value=b"test bytes"))
        await feed.permissions(session, source.id, author, revision=0, consent=True, fixed=[("video_1", file)])
        assert stage.await_args.kwargs["data"] == b"test bytes"
        view = await feed.permissions(session, source.id, author)
        assert not view["recipe"]["slots"][0]["replaceable"] and asset.id not in str(view)
        bound = await feed.load_feed(session, -source.id, 1)
        assert not bound.recipe.public()["slots"][0]["replaceable"]
        assert asset.id not in str(bound.recipe.public())
        assert "never-import" not in str(bound.recipe)
        monkeypatch.setattr(checkout, "verify_private_publication_asset", AsyncMock(
            return_value=(None, MediaProbe(width=64, height=64, duration_seconds=2.5)),
        ))
        quote = await checkout.resolve_curated_checkout(session, bound, user_id=42, reader_assets={})
        assert quote.quote.reserve.credits == Decimal("22")
        with pytest.raises(HTTPException):
            await checkout.resolve_curated_checkout(session, bound, user_id=42, reader_assets={"video_1": asset.id})
        await repository.remove_from_feed(session, source.id, owner)
        source.is_public_feed = True
        await session.commit()
        with pytest.raises(HTTPException):
            await feed.load_feed(session, -source.id, 1)
