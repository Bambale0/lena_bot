from __future__ import annotations

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import api  # noqa: F401 - existing runtime initialization before DB imports
from api.happywan_trend_recipe import TrendRecipe
from db.happywan_trend_repository import load_bound_public_trend, stage_publication
from db.models import (
    Base,
    HappyWanTrendAsset,
    HappyWanTrendPublication,
    PromptCategory,
    PromptStatus,
    TrendCategory,
    User,
    UserPrompt,
)


@pytest_asyncio.fixture
async def pg_sessions():
    dsn = os.getenv("APIX_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("APIX_TEST_POSTGRES_URL required for publication-store integration tests")
    schema = f"happywan_trends_{uuid4().hex}"
    admin = create_async_engine(dsn)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(dsn, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
                model.__table__ for model in (User, TrendCategory, UserPrompt,
                                              HappyWanTrendAsset, HappyWanTrendPublication)
            ]))
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_publication_requires_exact_scope_rights_kind_and_revision(pg_sessions):
    fixed = str(uuid4())
    recipe = TrendRecipe.model_validate({
        "prompt": "Animate @Video 1", "options": {"scenario": "reference", "duration": 3},
        "slots": [{"id": "motion", "kind": "video", "title": "Движение", "fixed_publication_asset": fixed}],
    })
    async with pg_sessions() as session:
        owner = User(tg_id=70231, referral_code="publication-operator", credits=0)
        session.add(owner)
        await session.flush()
        target, unrelated = [UserPrompt(
            author_id=owner.id, title=title, description="", category=next(iter(PromptCategory)),
            prompt_text="Preview", model="happywan", status=PromptStatus.approved, is_public=True,
        ) for title in ("Target", "Unrelated")]
        session.add_all((target, unrelated))
        await session.flush()
        grant = HappyWanTrendAsset(
            trend_id=unrelated.id, id=fixed, kind="video", digest="a" * 64, byte_size=10, media_type="video/mp4",
            rights_confirmed=True, granted_by_user_id=owner.id,
        )
        session.add(grant)
        await session.commit()
        target_id, owner_id = target.id, owner.id
        args = {"actor_id": owner_id, "recipe": recipe, "expected_previous_revision": 0}
        with pytest.raises(HTTPException) as outside_scope:
            await stage_publication(session, target_id, **args)
        assert outside_scope.value.status_code == 409
        await session.rollback()

        target_grant = HappyWanTrendAsset(
            trend_id=target_id, id=fixed, kind="video", digest="a" * 64, byte_size=10, media_type="video/mp4",
            rights_confirmed=True, granted_by_user_id=owner_id,
        )
        session.add(target_grant)
        await session.commit()
        assert await stage_publication(session, target_id, **args) == 1
        await session.commit()
        bound = await load_bound_public_trend(session, target_id, expected_revision=1, lock=True)
        assert bound.fixed_assets[fixed].trend_id == target_id
        assert fixed not in str(bound.recipe.public())
        assert await stage_publication(session, target_id, **{**args, "expected_previous_revision": 1}) == 2
        await session.commit()
        with pytest.raises(HTTPException) as stale_revision:
            await load_bound_public_trend(session, target_id, expected_revision=1, lock=True)
        assert stale_revision.value.status_code == 409
        await session.rollback()

        grant = await session.get(HappyWanTrendAsset, (target_id, fixed))
        grant.revoked_at = datetime.now(timezone.utc)
        await session.commit()
        with pytest.raises(HTTPException) as revoked:
            await load_bound_public_trend(session, target_id, expected_revision=2, lock=True)
        assert revoked.value.status_code == 409
