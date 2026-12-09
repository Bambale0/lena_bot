"""Check durable one-shot consent and unpublished media before a smoke dispatch."""
from __future__ import annotations

from fastapi import HTTPException

from api.happywan_canary_access import canary_scope_for, private_trend
from core.happywan_canary import active_canary
from db.models import HappyWanCanaryUse, User


async def require_canary_trial(session, *, generation_id: int, owner_id: int, receipt: dict, dispatching: bool) -> None:
    trial = receipt.get("canary_trial_id")
    trend_id = receipt.get("trend_id")
    if not isinstance(trial, str) or type(trend_id) is not int:
        raise HTTPException(404, "Тестовый запуск недоступен.")
    use = await session.get(HappyWanCanaryUse, trial)
    if use is None or (use.generation_id, use.owner_id, use.trend_id) != (generation_id, owner_id, trend_id):
        raise HTTPException(404, "Тестовый запуск недоступен.")
    if dispatching:
        scope = active_canary()
        user = await session.get(User, owner_id)
        if scope is None or str(scope.trial_id) != trial or user is None or await canary_scope_for(session, user, trend_id) != scope:
            raise HTTPException(404, "Тестовый запуск недоступен.")
    # An already submitted task may fetch its signed file during the token TTL
    # after the canary config expires. This cannot start an additional job.
    await private_trend(session, trend_id)
