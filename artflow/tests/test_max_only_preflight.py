"""NULL preflight is preventive only: registration is independently disabled by default."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.miniapp_auth import create_web_auth_token, verify_web_auth_token
from db import repository as repo
from db.models import Base, User


@pytest.mark.asyncio
async def test_missing_legacy_identity_never_queries_or_updates():
    session = AsyncMock()
    assert await repo.get_user_by_tg_id(session, None) is None
    assert await repo.ban_user(session, None) is False
    assert await repo.unban_user(session, None) is False
    assert await repo.bind_user_telegram(session, user_id=1, tg_id=None) is None
    with pytest.raises(ValueError, match="Telegram identity"):
        await repo.create_user(session, None, None, None, 100)
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.flush.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_positive_and_negative_legacy_id_lookup_and_ban_unchanged():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[User.__table__]))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            session.add_all([
                User(id=1, tg_id=101, referral_code="telegram", is_banned=False),
                User(id=2, tg_id=-202, referral_code="legacy-web", is_banned=False),
                User(id=3, tg_id=303, referral_code="blocked", is_banned=True),
            ])
        async with factory() as session:
            assert (await repo.get_user_by_tg_id(session, 101)).id == 1
            assert (await repo.get_user_by_tg_id(session, -202)).id == 2
            assert await repo.get_all_user_ids(session) == [101]
            assert await repo.ban_user(session, -202)
            assert (await session.get(User, 2)).is_banned is True
            assert await repo.unban_user(session, -202)
            assert (await session.get(User, 2)).is_banned is False
            assert not await repo.ban_user(session, None)
            assert (await session.scalars(select(User.tg_id).order_by(User.id))).all() == [101, -202, 303]
            # Existing legacy contact-to-Telegram binding is unchanged when
            # independently verified by its original caller.
            assert await repo.bind_user_telegram(session, user_id=2, tg_id=101) is None
            linked = await repo.bind_user_telegram(session, user_id=2, tg_id=404)
            assert linked.id == 2 and linked.tg_id == 404 and linked.referral_code == "legacy-web"
        # 072 deliberately allows NULL only under its database invariant.
        assert User.__table__.c.tg_id.nullable is True
    finally:
        await engine.dispose()


def test_legacy_web_negative_auth_token_unchanged():
    assert verify_web_auth_token(create_web_auth_token(-202)) == -202
    assert verify_web_auth_token(create_web_auth_token(101)) == 101


@pytest.mark.asyncio
async def test_future_nullable_fixture_filter_never_broadcasts_null_or_negative():
    from sqlalchemy import text

    from db import broadcast_repository

    # Synthetic local test schema only. Production ORM/migration remains NOT NULL.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, tg_id BIGINT, is_banned BOOLEAN NOT NULL)"))
            await conn.execute(text("INSERT INTO users VALUES (1,101,0),(2,-202,0),(3,NULL,0),(4,NULL,1),(5,505,1)"))
        async with async_sessionmaker(engine)() as session:
            assert await repo.get_all_user_ids(session) == [101]
            assert await broadcast_repository.get_recipient_ids(session) == [101]
            assert await broadcast_repository.count_non_telegram_users(session) == 2
            assert await repo.get_user_by_tg_id(session, None) is None
            assert not await repo.ban_user(session, None)
            assert not await repo.unban_user(session, None)
            rows = (await session.execute(text("SELECT id,is_banned FROM users ORDER BY id"))).all()
            assert [tuple(row) for row in rows] == [(1,0),(2,0),(3,0),(4,1),(5,1)]
    finally:
        await engine.dispose()
