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
)
from db.canonical_feed import (
    set_publication as set_publication_with_media,
)
from db.feed_engagement import FeedEngagement
from db.models import (
    Base,
    Generation,
    GenerationStatus,
    GenerationType,
    HappyWanFeedRevision,
    ImageSession,
    InternalRateBucket,
    InternalRequestNonce,
    PlatformIdentity,
    TrendCategory,
    User,
    UserPrompt,
)


async def set_publication(session, **kwargs):
    return await set_publication_with_media(session, approved_media=lambda generation: True, **kwargs)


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
                PlatformIdentity.__table__, InternalRateBucket.__table__, InternalRequestNonce.__table__,
                TrendCategory.__table__, UserPrompt.__table__,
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
            s.add_all([PlatformIdentity(id=str(uuid4()), platform="max", subject=i+10000, user_id=i) for i in (1, 2, 3)])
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


@pytest.mark.asyncio
async def test_signed_feed_write_api(sessions, monkeypatch, tmp_path):
    import hashlib
    import hmac
    import json
    import time

    import httpx
    from fastapi import FastAPI
    from pydantic import SecretStr

    from api.internal_feed_write import router
    from api.internal_identity import signing_bytes
    from core.config import settings
    from db.session import get_session

    app = FastAPI()
    app.include_router(router)

    async def get_test_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = get_test_session
    secret = b"fixture-secret-only-not-production-xyz"
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_FEED_WRITE_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"fixture": SecretStr(secret.decode())})
    prefix = "/internal/v1/feed/10"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        async def send(method, path, body=b"", actor=10001, nonce=None, tamper=False):
            timestamp, nonce = str(int(time.time())), nonce or uuid4().hex
            signature = hmac.new(secret, signing_bytes(method, path, "fixture", str(actor), timestamp,
                                                       nonce, body), hashlib.sha256).hexdigest()
            return await client.request(method, path, content=body + (b" " if tamper else b""), headers={
                "x-apix-key-id": "fixture", "x-apix-actor": str(actor), "x-apix-timestamp": timestamp,
                "x-apix-nonce": nonce, "x-apix-signature": signature,
            })

        publish = b'{"published":true,"expected_revision":0}'
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_FEED_WRITE_ENABLED", True)
        assert (await client.put(prefix+"/publication", content=publish)).status_code == 401
        assert (await send("PUT", prefix+"/publication", publish, tamper=True)).status_code == 401
        assert (await send("PUT", prefix+"/publication", publish, actor=10002)).status_code == 404
        assert (await send("PUT", prefix+"/publication", publish, actor=10004)).status_code == 404
        for bad in (b'{"published":true,"expected_revision":0,"owner_id":1}',
                    b'{"published":true,"published":false,"expected_revision":0}',
                    b'{"published":1,"expected_revision":0}'):
            assert (await send("PUT", prefix+"/publication", bad)).status_code == 422
        # Owner is valid, but the original provider URL is not approved local media.
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 403
        assert (await send("GET", prefix+"/publication")).json() == {"id": 10, "published": False, "revision": 0}
        origin = "https://fixture.example"
        monkeypatch.setattr("api.public_files.UPLOAD_ROOT", tmp_path)
        monkeypatch.setattr("api.internal_identity.UPLOAD_ROOT", tmp_path)
        monkeypatch.setattr(settings, "WEB_PUBLIC_URL", origin)
        monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", origin)
        monkeypatch.setattr(settings, "STATIC_UPLOAD_URL_PATH", "/static/upload")
        monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_URL_PATH", "/static/upload")
        async with sessions.begin() as s:
            await s.execute(update(Generation).where(Generation.id == 10).values(
                result_url=origin+"/static/upload/own.png"))
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 403
        # A local path that is not decodable as its existing media kind is denied.
        local = tmp_path / "own.png"
        local.write_bytes(b"not an image")
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 403
        import base64

        local.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0yQAAAAASUVORK5CYII="))
        nonce = uuid4().hex
        result = await send("PUT", prefix+"/publication", publish, nonce=nonce)
        assert result.status_code == 200 and result.json() == {"id": 10, "published": True, "revision": 1}
        assert (await send("PUT", prefix+"/publication", publish, nonce=nonce)).status_code == 409
        assert (await send("GET", prefix+"/publication", actor=10002)).status_code == 404
        assert (await send("GET", prefix+"/revision", actor=10002)).json() == {"id": 10, "revision": 1}
        assert (await send("GET", prefix+"/like", actor=10002)).json() == {
            "id": 10, "liked": False, "likes_count": 7,
        }
        for _ in range(2):
            assert (await send("PUT", prefix+"/like", b'{"liked":true}', actor=10002)).json() == {
                "id": 10, "liked": True, "likes_count": 8,
            }
            shared = await send("POST", prefix+"/share", actor=10002)
            assert shared.status_code == 200 and shared.json() == {"id": 10, "shares_count": 1}
        assert (await send("GET", prefix+"/like", actor=10002)).json()["liked"] is True
        assert (await send("GET", prefix+"/like", actor=10001)).json()["liked"] is False
        # Two authenticated requests against the same desired-state writer.
        concurrent = await asyncio.gather(*[
            send("PUT", prefix+"/like", b'{"liked":false}', actor=10002)
            for _ in range(2)
        ])
        assert all(r.status_code == 200 and r.json()["likes_count"] == 7 for r in concurrent)
        # Media may disappear after publication; owner must still withdraw.
        local.unlink()
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 403
        withdraw = json.dumps({"published": False, "expected_revision": 1}).encode()
        response = await send("PUT", prefix+"/publication", withdraw)
        assert response.json() == {"id": 10, "published": False, "revision": 2}
        assert (await send("GET", prefix+"/revision", actor=10002)).status_code == 404
        assert (await send("GET", prefix+"/like", actor=10002)).status_code == 404
        assert (await send("POST", prefix+"/share", actor=10002)).status_code == 404
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 403
        # Restore valid media to distinguish stale opposite revision from media denial.
        local.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0yQAAAAASUVORK5CYII="))
        assert (await send("PUT", prefix+"/publication", publish)).status_code == 409


@pytest.mark.asyncio
async def test_legacy_and_canonical_writers_serialize_on_generation(sessions):
    from db.feed_engagement import record_feed_engagement, record_feed_engagement_in

    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)

    # Legacy write holds generation and engagement locks in caller transaction.
    async with sessions.begin() as legacy:
        result = await record_feed_engagement_in(legacy, generation_id=10, user_id=2, action="like")
        assert result.created
        async def desired_unlike():
            async with sessions.begin() as canonical:
                return await set_feed_like(canonical, actor_id=2, generation_id=10, liked=False)
        pending = asyncio.create_task(desired_unlike())
        await asyncio.sleep(.1)
        assert not pending.done()
    assert (await asyncio.wait_for(pending, 5)).likes_count == 7

    # Withdrawal holding Generation lock prevents legacy share insert, not
    # merely the subsequent aggregate UPDATE. No orphan engagement is created.
    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=False, expected_revision=1)
        async def legacy_share():
            async with sessions() as other:
                return await record_feed_engagement(other, generation_id=10, user_id=2, action="share")
        pending = asyncio.create_task(legacy_share())
        await asyncio.sleep(.1)
        assert not pending.done()
    assert (await asyncio.wait_for(pending, 5)).generation is None
    async with sessions() as s:
        rows = (await s.scalars(select(FeedEngagement).where(FeedEngagement.generation_id == 10))).all()
        assert rows == []
        gen = await s.get(Generation, 10)
        assert gen.likes_count == 7 and gen.shares_count == 0


@pytest.mark.asyncio
async def test_stale_legacy_publish_still_performs_real_visibility_transition(sessions):
    from db.feed_publication import mark_legacy_feed_published

    async with sessions.begin() as s:
        await set_publication(s, actor_id=1, generation_id=10, published=True, expected_revision=0)
    # Legacy route reads a public row before (potentially slow) media mirroring.
    async with sessions.begin() as legacy:
        gen = await legacy.get(Generation, 10)
        assert gen.is_public_feed is True
        async with sessions.begin() as common:
            await set_publication(common, actor_id=1, generation_id=10, published=False, expected_revision=1)
        # ORM identity map still thinks True; simple assignment is a no-op.
        assert gen.is_public_feed is True
        assert not await mark_legacy_feed_published(legacy, gen_id=10, owner_id=2)
        assert await mark_legacy_feed_published(legacy, gen_id=10, owner_id=1)
        gen.is_public_feed = True
    async with sessions.begin() as s:
        assert await require_public_revision(s, actor_id=2, generation_id=10, expected_revision=3) == 3
        gen = await s.get(Generation, 10)
        assert gen.is_prompt_library is False


@pytest.mark.asyncio
async def test_signed_public_trends_visibility_and_revocable_preview(sessions, monkeypatch, tmp_path):
    import base64
    import hashlib
    import hmac
    import time

    import httpx
    from fastapi import FastAPI
    from pydantic import SecretStr

    from api.internal_identity import signing_bytes
    from api.internal_trends_read import router
    from core.config import settings
    from db.models import PromptCategory, PromptStatus
    from db.session import get_session

    origin = "https://fixture.example"
    preview_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0yQAAAAASUVORK5CYII=")
    (tmp_path / "preview.png").write_bytes(preview_bytes)
    monkeypatch.setattr("api.public_files.UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr("api.internal_identity.UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", origin)
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", origin)
    monkeypatch.setattr(settings, "STATIC_UPLOAD_URL_PATH", "/static/upload")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_URL_PATH", "/static/upload")
    async with sessions.begin() as s:
        s.add_all([TrendCategory(id=1, key="visible", title="Visible", sort_order=1, is_visible=True),
                   TrendCategory(id=2, key="hidden", title="Hidden", sort_order=2, is_visible=False)])
        await s.flush()
        common = dict(author_id=1, title="Public title", description="Public description",
                      category=PromptCategory.other, prompt_text="PRIVATE PROMPT AND REFERENCE", model="private-provider",
                      trend_user_fields=[{"private": "secret-reference"}], tags=["trend", "private-parameter"],
                      status=PromptStatus.approved, is_public=True, trend_category_id=1)
        s.add_all([
            UserPrompt(id=100, **common, preview_url=origin+"/static/upload/preview.png"),
            UserPrompt(id=101, **{**common, "trend_category_id": None, "tags": ["trend", "trend-category:visible"]},
                       preview_url="https://provider.example/private-preview?token=secret"),
            UserPrompt(id=102, **{**common, "trend_category_id": 2}),
            UserPrompt(id=103, **{**common, "status": PromptStatus.pending}),
            UserPrompt(id=104, **{**common, "is_public": False}),
            UserPrompt(id=105, **{**common, "tags": ["not-a-trend"]}),
            UserPrompt(id=106, **{**common, "trend_category_id": None,
                                 "tags": ["trend", "trend-category:hidden", "trend-category:visible"]}),
        ])

    app = FastAPI()
    app.include_router(router)

    async def get_test_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = get_test_session
    secret = b"fixture-trend-secret-only-not-production"
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_TRENDS_READ_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"fixture": SecretStr(secret.decode())})
    prefix = "/internal/v1/trends"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        async def send(path, actor=10004):
            timestamp, nonce = str(int(time.time())), uuid4().hex
            signature = hmac.new(secret, signing_bytes("GET", path, "fixture", str(actor), timestamp,
                                                       nonce, b""), hashlib.sha256).hexdigest()
            return await client.get(path, headers={
                "x-apix-key-id": "fixture", "x-apix-actor": str(actor), "x-apix-timestamp": timestamp,
                "x-apix-nonce": nonce, "x-apix-signature": signature,
            })
        assert (await send(prefix)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_TRENDS_READ_ENABLED", True)
        assert (await client.get(prefix)).status_code == 401
        assert (await send(prefix, actor=10003)).status_code == 403
        first = await send(prefix+"?limit=1")
        assert first.status_code == 200 and len(first.json()["items"]) == 1
        cursor = first.json()["next_cursor"]
        second = await send(prefix+"?limit=1&cursor="+cursor)
        ids = {first.json()["items"][0]["id"], second.json()["items"][0]["id"]}
        assert ids == {"100", "101"} and second.json()["next_cursor"] is None
        assert (await send(prefix+"?cursor="+cursor+"x")).status_code == 422
        for response in (first, second):
            assert not any(x in response.text for x in ("PRIVATE", "secret", "private-provider", "provider.example", "prompt_text", "private-parameter"))
        for prompt_id in (102, 103, 104, 105, 106):
            assert (await send(prefix+f"/{prompt_id}")).status_code == 404
            assert (await send(prefix+f"/{prompt_id}/preview")).status_code == 404
        detail = await send(prefix+"/100", actor=10001)
        assert detail.json()["preview"] == {"path": prefix+"/100/preview", "type": "image"}
        assert detail.json()["can_run"] is False
        assert (await send(prefix+"/101")).json()["preview"] is None
        assert (await send(prefix+"/101/preview")).status_code == 404
        media = await send(prefix+"/100/preview")
        assert media.content == preview_bytes
        assert media.headers["cache-control"] == "private, no-store"
        async with sessions.begin() as s:
            await s.execute(update(TrendCategory).where(TrendCategory.id == 1).values(is_visible=False))
        assert (await send(prefix+"/100")).status_code == 404
        assert (await send(prefix+"/100/preview")).status_code == 404
        assert (await send(prefix)).json()["items"] == []
