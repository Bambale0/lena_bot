"""Revision and rights checks for curated HappyWan trends.

These methods deliberately do not admit a generation or commit. The publisher
and wallet caller include their changes in the existing outer transaction.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_contract import HAPPYWAN_MODEL
from api.happywan_trend_recipe import TrendRecipe
from db.models import HappyWanTrendAsset, HappyWanTrendPublication, PromptStatus, UserPrompt


@dataclass(frozen=True, slots=True)
class BoundTrend:
    trend_id: int
    revision: int
    recipe: TrendRecipe
    fixed_assets: dict[str, HappyWanTrendAsset]


async def _parent(session: AsyncSession, trend_id: int, *, lock: bool) -> UserPrompt:
    query = select(UserPrompt).where(UserPrompt.id == trend_id, UserPrompt.model == HAPPYWAN_MODEL)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    trend = await session.scalar(query)
    if trend is None:
        raise HTTPException(404, "Тренд HappyWan не найден.")
    return trend


async def _latest(session: AsyncSession, trend_id: int) -> HappyWanTrendPublication | None:
    return await session.scalar(
        select(HappyWanTrendPublication)
        .where(HappyWanTrendPublication.trend_id == trend_id)
        .order_by(HappyWanTrendPublication.revision.desc()).limit(1),
    )


async def _assets(
    session: AsyncSession, trend_id: int, recipe: TrendRecipe, *, lock: bool,
) -> dict[str, HappyWanTrendAsset]:
    needed = {s.fixed_publication_asset for s in recipe.slots if s.fixed_publication_asset}
    if not needed:
        return {}
    query = select(HappyWanTrendAsset).where(
        HappyWanTrendAsset.trend_id == trend_id,
        HappyWanTrendAsset.id.in_(needed),
        HappyWanTrendAsset.rights_confirmed.is_(True),
        HappyWanTrendAsset.revoked_at.is_(None),
    ).order_by(HappyWanTrendAsset.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    assets = {asset.id: asset for asset in (await session.scalars(query)).all()}
    for slot in recipe.slots:
        handle = slot.fixed_publication_asset
        if handle and (handle not in assets or assets[handle].kind != slot.kind):
            raise HTTPException(409, "Разрешённый материал тренда недоступен. Кредиты не списаны.")
    return assets


async def load_bound_public_trend(
    session: AsyncSession, trend_id: int, *, expected_revision: int | None = None, lock: bool = False,
    private_canary: bool = False,
) -> BoundTrend:
    """The launch recheck must use lock=True in the wallet transaction."""
    if trend_id < 0 and not private_canary:
        from api.happywan_feed import load_feed
        return await load_feed(session, trend_id, expected_revision, lock)
    parent = await _parent(session, trend_id, lock=lock)
    visible = (
        not parent.is_public and parent.status == PromptStatus.pending
        if private_canary else parent.is_public and parent.status == PromptStatus.approved
    )
    if not visible:
        raise HTTPException(404, "Тренд HappyWan не найден.")
    row = await _latest(session, trend_id)
    if row is None:
        raise HTTPException(404, "Рецепт тренда HappyWan не опубликован.")
    if expected_revision is not None and row.revision != expected_revision:
        raise HTTPException(409, "Рецепт изменился. Открой тренд и проверь цену заново.")
    try:
        recipe = TrendRecipe.model_validate(row.recipe)
    except ValueError as exc:
        raise HTTPException(409, "Рецепт тренда HappyWan недоступен.") from exc
    assets = await _assets(session, trend_id, recipe, lock=lock)
    return BoundTrend(trend_id, row.revision, recipe, assets)


async def stage_publication(
    session: AsyncSession, trend_id: int, *, actor_id: int, recipe: TrendRecipe,
    expected_previous_revision: int,
) -> int:
    """Called only by the admin after upload/explicit grant; never grants rights."""
    await _parent(session, trend_id, lock=True)
    current = await _latest(session, trend_id)
    prior_revision = current.revision if current is not None else 0
    if prior_revision != expected_previous_revision:
        raise HTTPException(409, "Этот тренд уже изменился. Обнови редактор.")
    await _assets(session, trend_id, recipe, lock=True)
    revision = prior_revision + 1
    session.add(HappyWanTrendPublication(
        trend_id=trend_id, revision=revision, recipe=recipe.model_dump(mode="json"),
        published_by_user_id=actor_id,
    ))
    await session.flush()
    return revision
