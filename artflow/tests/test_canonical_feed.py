"""Regression tests for the unmounted canonical feed writer."""
from __future__ import annotations

import asyncio
import importlib
import os
from dataclasses import asdict
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.canonical_feed import (
    FeedConflict,
    FeedForbidden,
    FeedNotFound,
    record_feed_share,
    require_public_revision,
    set_feed_like,
    set_publication,
)
from db.feed_engagement import FeedEngagement
from db.models import (
    Base,
    Generation,
    GenerationStatus,
    GenerationType,
    HappyWanFeedRevision,
    ImageSession,
    User,
)


@pytest_asyncio.fixture
async def sessions():
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL (backend-quality CI)")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Canonical feed fixture requires a dedicated local test database")
    url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = "canonical_feed_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
                User.__table__, ImageSession.__table__, Generation.__table__,
                FeedEngagement.__table__, HappyWanFeedRevision.__table__,
            ]))
            migration = importlib.import_module("db.migrations.versions.067_canonical_feed")
            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
            await conn.run_sync(upgrade)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as s:
            s.add_all([
                User(id=1, tg_id=101, referral_code="actor1", is_banned=False),
                User(id=2, tg_id=102, referral_code="actor2", is_banned=False),
                User(id=3, tg_id=103, referral_code="actor3", is_banned=True),
            ])
            await s.flush()
            s.add(Generation(id=10, user_id=1, model="nano-banana-2", gen_type=GenerationType.image,
                             prompt="private prompt", result_url="https://example.test/own.jpg",
                             status=GenerationStatus.done, likes_count=7))
            await s.flush()
            common = {"user_id": 1, "prompt": "private", "result_url": "https://example.test/result", "status": GenerationStatus.done}
            s.add_all([
                Generation(id=11, model="nano-banana-2", gen_type=GenerationType.image, source_feed_gen_id=10, **common),
                Generation(id=12, model="nano-banana-2", gen_type=GenerationType.image, input_params='{"hidden_prompt":true}', **common),
                Generation(id=13, model="happywan", gen_type=GenerationType.video, source_feed_gen_id=10, input_params='{"hidden_prompt":true}', **common),
                Generation(id=14, model="nano-banana-2", gen_type=GenerationType.image, user_id=1, prompt="private", status=GenerationStatus.pending),
                Generation(id=15, model="nano-banana-2", gen_type=GenerationType.image, input_params='{bad-json', **common),
            ])
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_publication_policy_revision_and_rollback(sessions):
    async with sessions.begin() as s:
        for actor, work in [(2, 10), (1, 14)]:
            with pytest.raises(FeedNotFound):
                await set_publication(s, actor_id=actor, generation_id=work, published=True, expected_revision=0)
        for work in (11, 12, 15):
            with pytest.raises(FeedForbidden):
                await set_publication(s, actor_id=1, generation_id=work, published=True, expected_revision=0)
        with pytest.raises(FeedForbidden):
            await set_publication(s, actor_id=3, generation_id=10, published=True, expected_revision=0)
        status = await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)
        assert asdict(status) == {"id": 10, "published": True, "revision": 1}
        # Retransmission of an exact desired state does not advance revision.
        status = await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)
        assert status.revision == 1
        await set_publication(s, actor_id=1, generation_id=13, published=True, expected_revision=0)
        assert await require_public_revision(s, actor_id=2, generation_id=13, expected_revision=1) == 1

    # Withdrawal revokes both common revision and native HappyWan grant.
    async with sessions.begin() as s:
        with pytest.raises(FeedNotFound):
            await set_publication(s, actor_id=2, generation_id=13, published=False, expected_revision=1)
        with pytest.raises(FeedConflict):
            await set_publication(s, actor_id=1, generation_id=13, published=False, expected_revision=0)
        withdrawal = await set_publication(s, actor_id=1, generation_id=13, published=False, expected_revision=1)
        assert withdrawal.revision == 2
        with pytest.raises(FeedNotFound):
            await require_public_revision(s, actor_id=2, generation_id=13, expected_revision=1)
        # Repeated desired false does not duplicate HappyWan revocation.
        assert (await set_publication(s, actor_id=1, generation_id=13, published=False, expected_revision=1)).revision == 2
        rows = (await s.scalars(select(HappyWanFeedRevision).where(HappyWanFeedRevision.generation_id == 13))).all()
        assert len(rows) == 1 and rows[0].grants == {"_feed_unpublished": True}
        g = await s.get(Generation, 13)
        assert g.result_url == "https://example.test/result" and g.is_prompt_library is False
    # Existing unmodified legacy UPDATE also advances metadata-only trigger.
    async with sessions.begin() as s:
        await s.execute(update(Generation).where(Generation.id == 13).values(is_public_feed=True))
        await s.execute(update(Generation).where(Generation.id == 13).values(is_public_feed=True))
        with pytest.raises(FeedConflict):
            await require_public_revision(s, actor_id=2, generation_id=13, expected_revision=1)
        assert await require_public_revision(s, actor_id=2, generation_id=13, expected_revision=3) == 3
    with pytest.raises(RuntimeError):
        async with sessions.begin() as s:
            await set_publication(s, actor_id=1, generation_id=13, published=False, expected_revision=3)
            raise RuntimeError("rollback")
    async with sessions.begin() as s:
        assert await require_public_revision(s, actor_id=2, generation_id=13, expected_revision=3) == 3


@pytest.mark.asyncio
async def test_desired_likes_serialize_and_preserve_legacy_counter(sessions):
    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)

    async def like(actor, liked):
        async with sessions.begin() as s:
            return await set_feed_like(s, actor_id=actor, generation_id=10, liked=liked)

    assert [x.likes_count for x in await asyncio.gather(like(2, True), like(2, True))] == [8, 8]
    assert (await like(1, True)).likes_count == 9
    assert [x.likes_count for x in await asyncio.gather(like(2, False), like(2, False))] == [8, 8]
    async with sessions.begin() as s:
        # Legacy denormalized count may be below engagement count; unlike cannot underflow.
        await s.execute(update(Generation).where(Generation.id == 10).values(likes_count=0))
    assert (await like(1, False)).likes_count == 0
    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=False, expected_revision=1)
    with pytest.raises(FeedNotFound):
        await like(2, True)
    with pytest.raises(FeedForbidden):
        await like(3, True)



@pytest.mark.asyncio
async def test_share_records_once_per_canonical_actor_and_never_returns_recipe(sessions):
    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)

    async def share(actor):
        async with sessions.begin() as s:
            return await record_feed_share(s, actor_id=actor, generation_id=10)

    assert [asdict(x) for x in await asyncio.gather(share(2), share(2))] == [
        {"id": 10, "shares_count": 1}, {"id": 10, "shares_count": 1},
    ]
    assert (await share(1)).shares_count == 2
    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=False, expected_revision=1)
    with pytest.raises(FeedNotFound):
        await share(2)


@pytest.mark.asyncio
async def test_unpublish_wins_locked_race_against_like_and_stale_launch(sessions):
    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)

    async def add_like():
        async with sessions.begin() as s:
            await set_feed_like(s, actor_id=2, generation_id=10, liked=True)

    async def launch_guard():
        async with sessions.begin() as s:
            await require_public_revision(s, actor_id=2, generation_id=10, expected_revision=1)

    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=False, expected_revision=1)
        like_task = asyncio.create_task(add_like())
        launch_task = asyncio.create_task(launch_guard())
        await asyncio.sleep(.1)
        assert not like_task.done() and not launch_task.done()
    for task in (like_task, launch_task):
        with pytest.raises(FeedNotFound):
            await asyncio.wait_for(task, timeout=5)
    async with sessions.begin() as s:
        assert (await s.get(Generation, 10)).likes_count == 7


@pytest.mark.asyncio
async def test_missing_trigger_fails_closed_instead_of_accepting_untracked_publication(sessions):
    with pytest.raises(RuntimeError, match="revision transition missing"):
        async with sessions.begin() as s:
            await s.execute(text("DROP TRIGGER trg_canonical_feed_revision ON generations"))
            await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)
    async with sessions.begin() as s:
        assert (await s.get(Generation, 10)).is_public_feed is False
        assert (await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)).revision == 1
