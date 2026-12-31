"""No fake Telegram recipient; no actual NULL user provisioning."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import miniapp_routes
from core.telegram_identity import positive_telegram_id, telegram_recipient_id
from db import repository as repo


@pytest.mark.parametrize("value", [None, -1, 0, False, True, "123", 2**63, 1.0])
def test_only_real_positive_integer_telegram_id(value):
    assert positive_telegram_id(value) is None
    assert telegram_recipient_id(SimpleNamespace(tg_id=value)) is None
    assert telegram_recipient_id(SimpleNamespace(tg_id=42)) == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("tg_id", [None, -123])
async def test_reconciled_helpers_never_construct_bot_for_non_telegram(monkeypatch, tg_id):
    bot = MagicMock(side_effect=AssertionError("Must not construct bot"))
    monkeypatch.setattr(miniapp_routes, "Bot", bot)
    user = SimpleNamespace(id=7, tg_id=tg_id)
    gen = SimpleNamespace(id=99, task_id="fixture", result_url="https://example.test/video.mp4")
    assert await miniapp_routes._notify_reconciled_video_result_in_bot(user=user, gen=gen) is False
    assert await miniapp_routes._notify_reconciled_video_failure_in_bot(user=user, gen=gen) is False
    await miniapp_routes._notify_direct_image_result_in_bot(user=user, gen=gen, result_urls=["https://example.test/a.jpg"])
    bot.assert_not_called()


@pytest.mark.asyncio
async def test_admin_targeted_canonical_ban_and_null_dto(monkeypatch):
    admin = SimpleNamespace(id=1, tg_id=900)
    target = SimpleNamespace(id=7, tg_id=None, username=None, full_name=None, photo_url=None,
                             credits=0, referral_balance=0, language="ru", is_banned=False, created_at=None)
    monkeypatch.setattr(miniapp_routes.settings, "ADMIN_IDS", [900])
    monkeypatch.setattr(miniapp_routes.repo, "get_user_by_id", AsyncMock(return_value=target))
    monkeypatch.setattr(miniapp_routes.repo, "get_user_withdrawal_requests", AsyncMock(return_value=[]))
    monkeypatch.setattr(miniapp_routes.repo, "count_user_referrals", AsyncMock(return_value=(0,0,0)))
    # Existing real admin DTO serializers, fixture rows only.
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar.return_value = 0
    session = AsyncMock()
    session.execute.return_value = result
    detail = await miniapp_routes.admin_user_detail(7, user=admin, session=session)
    assert detail["user"]["tg_id"] is None
    result.scalars.return_value.all.return_value = [target]
    listed = await miniapp_routes.admin_users(query=None, limit=25, user=admin, session=session)
    assert listed["items"][0]["tg_id"] is None
    # Actual canonical-id update on a synthetic test schema with two NULL identities.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, tg_id BIGINT, is_banned BOOLEAN NOT NULL)"))
            await conn.execute(text("INSERT INTO users VALUES (7,NULL,0),(8,NULL,0),(9,-123,0)"))
        async with async_sessionmaker(engine)() as db:
            response = await miniapp_routes.admin_user_ban(7, miniapp_routes.AdminBanRequest(banned=True), user=admin, session=db)
            assert response["changed"] is True
            rows = (await db.execute(text("SELECT id,is_banned FROM users ORDER BY id"))).all()
            assert [tuple(row) for row in rows] == [(7,1),(8,0),(9,0)]
            with pytest.raises(Exception) as exc:
                await miniapp_routes.admin_user_ban(7, miniapp_routes.AdminBanRequest(banned=False), user=target, session=db)
            assert exc.value.status_code == 403
            assert await repo.set_user_banned_by_id(db, None, banned=False) is False
    finally:
        await engine.dispose()
