"""Server-side isolation for one unpublished HappyWan QA trend."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select

from api.happywan_checkout import happywan_is_open
from api.happywan_contract import HAPPYWAN_MODEL
from api.happywan_launch import HAPPYWAN_TARIFF_KEYS, validate_happywan_tariffs
from core.config import settings
from core.happywan_canary import active_canary
from db.models import ModelCost, PromptStatus, UserPrompt


async def canary_scope_for(session, user, trend_id: int):
    scope = active_canary()
    if scope is None or not scope.allows(user, trend_id) or not settings.NEIRONYCH_API_KEY.strip():
        return None
    rows = await session.scalars(select(ModelCost).where(ModelCost.model_key.in_(HAPPYWAN_TARIFF_KEYS)))
    try:
        # Never allow the special path when the public base is open.
        validate_happywan_tariffs(list(rows), dark_canary_only=True)
    except ValueError:
        return None
    return scope


async def private_trend(session, trend_id: int):
    trend = await session.scalar(select(UserPrompt).where(
        UserPrompt.id == trend_id, UserPrompt.model == HAPPYWAN_MODEL,
        UserPrompt.is_public.is_(False), UserPrompt.status == PromptStatus.pending,
    ))
    if trend is None:
        raise HTTPException(404, "Тренд HappyWan не найден.")
    return trend


async def authorized_trend(session, user, trend_id: int):
    from api.trends_routes import _get_public_trend

    if await happywan_is_open(session):
        return await _get_public_trend(session, trend_id), None
    scope = await canary_scope_for(session, user, trend_id)
    if scope is None:
        raise HTTPException(404, "Тренд HappyWan не найден.")
    return await private_trend(session, trend_id), scope
