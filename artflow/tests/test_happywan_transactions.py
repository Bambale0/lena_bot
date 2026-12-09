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
            sync, tables=[model.__table__ for model in (User, Generation, ModelCost, CreditLedgerEntry, HappyWanIntent)],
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
