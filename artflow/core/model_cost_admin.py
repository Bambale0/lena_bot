"""Shared model-cost writer for the authenticated admin and protected ops."""
from sqlalchemy import update

from db.models import ModelCost


async def update_model_cost(session, model_id, values):
    result = await session.execute(
        update(ModelCost).where(ModelCost.id == model_id).values(**values).returning(ModelCost)
    )
    return result.scalar_one_or_none()
