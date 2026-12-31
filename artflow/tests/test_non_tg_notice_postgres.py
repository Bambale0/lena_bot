"""Actual row-lock/terminal receipt regression on isolated synthetic PostgreSQL."""
from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import miniapp_routes  # noqa: F401 - initialise existing API import order
from db import repository as repo
from db.models import Base, Generation, GenerationStatus, GenerationType, ImageSession, User


@pytest.mark.asyncio
async def test_real_postgres_non_tg_terminal_and_positive_single_claim(monkeypatch):
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Use only a dedicated local test DB")
    url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = "notice_fixture_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
                User.__table__, ImageSession.__table__, Generation.__table__,
            ]))
            # Test fixture only. Production ORM and migration remain NOT NULL.
            await conn.execute(text("ALTER TABLE users ALTER COLUMN tg_id DROP NOT NULL"))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as s:
            s.add_all([User(id=i, tg_id=tg_id, referral_code=f"fixture-{i}", credits=0)
                       for i,tg_id in ((1, None), (2, -202), (3, 303))])
            await s.flush()
            s.add_all([Generation(id=i, user_id=i, model="bytedance/seedance-2-5", gen_type=GenerationType.video,
                                  prompt="fixture", status=GenerationStatus.processing,
                                  task_id=f"neironych:fixture-{i}", input_params="{}") for i in (1,2,3)])
        monkeypatch.setattr(repo, "mirror_url", AsyncMock(side_effect=lambda url: url))
        monkeypatch.setattr(repo, "_publish_generation_update", AsyncMock())
        async def finish(i):
            async with factory() as s:
                return await repo.finish_generation(s, i, "https://example.test/fixture.mp4",
                    expected_task_id=f"neironych:fixture-{i}", queue_neironych_video_notice=True)
        assert all(await asyncio.gather(*(finish(i) for i in (1,2,3))))
        async def claim(i):
            async with factory() as s:
                return await repo.claim_neironych_video_notice(s, i)
        for i in (1,2):
            assert await asyncio.gather(claim(i), claim(i)) == [None,None]
            assert await finish(i) is None  # duplicate provider callback no new notice/attempt
        positive = await asyncio.gather(claim(3), claim(3))
        claims = [c for c in positive if c is not None]
        assert len(claims) == 1 and claims[0].attempt == 1
        async with factory() as s:
            assert await repo.complete_neironych_video_notice(s, 3, claims[0].token, delivered=True)
            assert not await repo.complete_neironych_video_notice(s, 3, claims[0].token, delivered=False)
            rows = (await s.scalars(select(Generation).order_by(Generation.id))).all()
            states = [json.loads(row.input_params)["neironych_video_notice"] for row in rows]
            assert [v["state"] for v in states] == ["not_applicable","not_applicable","sent"]
            assert all(v["reason"] == "no_telegram_recipient" and v["attempts"] == 0 for v in states[:2])
            assert states[2]["attempts"] == 1 and states[2]["sent_at"]
        assert User.__table__.c.tg_id.nullable is False
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()
