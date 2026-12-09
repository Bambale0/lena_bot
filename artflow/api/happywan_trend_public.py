"""Read-only public HappyWan recipe preparation; P1 router not mounted yet."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_checkout import happywan_is_open
from api.miniapp_auth import get_miniapp_user
from api.trends_routes import _get_public_trend
from core.trends import trend_public_payload
from db.happywan_trend_repository import load_bound_public_trend
from db.models import User
from db.session import get_session

router = APIRouter(prefix="/api/v1/trends", tags=["curated-happywan"])


@router.get("/{trend_id}/happywan/prepare")
async def prepare_happywan_trend(
    trend_id: int, session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
) -> dict:
    # Browser open only restores the public form. It cannot measure media, ask
    # the supplier, obtain a quote or admit a job.
    if not await happywan_is_open(session):
        raise HTTPException(404, "Тренд HappyWan не найден.")
    trend = await _get_public_trend(session, trend_id)
    bound = await load_bound_public_trend(session, trend_id)
    return {
        "trend": trend_public_payload(trend),
        "revision": bound.revision,
        "owner_id": user.id,
        "requires_confirmation": True,
        "recipe": bound.recipe.public(),
    }
