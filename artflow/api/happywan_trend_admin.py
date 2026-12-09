"""Curated HappyWan trend editor endpoints; included by the completed P1 rollout."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_checkout import happywan_is_open
from api.happywan_contract import HAPPYWAN_MODEL
from api.happywan_trend_media import MAX_ASSET_BYTES, stage_new_publication_asset
from api.happywan_trend_recipe import TrendRecipe
from api.miniapp_auth import get_miniapp_user
from api.trends_routes import _require_admin, _validate_preview_url
from core.happywan_canary import active_canary
from core.trends import (
    DEFAULT_TREND_CATEGORY,
    build_trend_tags,
    mirror_trend_category_tag,
    trend_category,
)
from db.happywan_trend_repository import stage_publication
from db.models import (
    HappyWanTrendAsset,
    HappyWanTrendPublication,
    PromptCategory,
    PromptStatus,
    User,
    UserPrompt,
)
from db.session import get_session
from db.trend_category_repository import require_existing_trend_category

router = APIRouter(prefix="/api/v1/admin/happywan-trends", tags=["curated-happywan"])


class TrendDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=3, max_length=60)
    description: str = Field(default="", max_length=200)
    category: str = Field(default=DEFAULT_TREND_CATEGORY, min_length=1, max_length=100)
    preview_url: str = Field(min_length=1, max_length=2048)


class TrendPublication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    previous_revision: int = Field(ge=0, strict=True)
    recipe: TrendRecipe


async def _lock_draft(session: AsyncSession, trend_id: int, *, archived_allowed: bool = False) -> UserPrompt:
    trend = await session.scalar(select(UserPrompt).where(
        UserPrompt.id == trend_id, UserPrompt.model == HAPPYWAN_MODEL,
    ).with_for_update().execution_options(populate_existing=True))
    if trend is None:
        raise HTTPException(404, "Черновик тренда HappyWan не найден.")
    if trend.status == PromptStatus.deactivated and not archived_allowed:
        raise HTTPException(409, "Тренд архивирован.")
    return trend


@router.post("", status_code=201)
async def create_happywan_draft(
    body: TrendDraft, session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
) -> dict:
    _require_admin(user)
    preview_url = _validate_preview_url(body.preview_url)
    title = body.title.strip()
    if len(title) < 3:
        raise HTTPException(422, "Название тренда слишком короткое.")
    try:
        category = await require_existing_trend_category(session, body.category)
        tags = mirror_trend_category_tag(build_trend_tags("video", {"category": category.key}), category.key)
    except ValueError as exc:
        raise HTTPException(422, "Не найдена категория трендов.") from exc
    trend = UserPrompt(
        author_id=user.id, title=title, description=body.description.strip(),
        category=PromptCategory.other, prompt_text="Закрытый сценарий HappyWan",
        preview_url=preview_url, model=HAPPYWAN_MODEL, tags=tags,
        is_public=False, status=PromptStatus.pending, trend_category_id=category.id,
        trend_user_fields=[],
    )
    session.add(trend)
    await session.flush()
    trend_id = trend.id
    await session.commit()
    return {"id": trend_id, "revision": 0, "private": True}


@router.post("/{trend_id}/assets", status_code=201)
async def upload_happywan_publication_asset(
    trend_id: int, file: UploadFile = File(...),
    explicit_reuse_grant: bool = Form(...),
    session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
) -> dict:
    _require_admin(user)
    if explicit_reuse_grant is not True:
        raise HTTPException(422, "Подтверди разрешение на использование файла в публичном рецепте.")
    # Read/probe outside the DB lock. Recheck after the upload, before writing
    # a rights grant. An unlinked private file is never publicly addressable.
    if await session.scalar(select(UserPrompt.id).where(
        UserPrompt.id == trend_id, UserPrompt.model == HAPPYWAN_MODEL, UserPrompt.status != PromptStatus.deactivated,
    )) is None:
        raise HTTPException(404, "Черновик тренда HappyWan не найден.")
    actor_id = user.id
    await session.rollback()
    data = await file.read(MAX_ASSET_BYTES + 1)
    try:
        obj = await stage_new_publication_asset(
            trend_id=trend_id, data=data, filename=file.filename or "", explicit_reuse_grant=True,
        )
    except ValueError as exc:
        raise HTTPException(422, "Не удалось проверить тип, размер или содержимое файла.") from exc
    await _lock_draft(session, trend_id)
    session.add(HappyWanTrendAsset(
        trend_id=trend_id, id=obj.id, kind=obj.kind.value, digest=obj.digest,
        byte_size=obj.byte_size, media_type=obj.media_type, rights_confirmed=True, granted_by_user_id=actor_id,
    ))
    await session.commit()
    return {"asset_id": obj.id, "kind": obj.kind.value}


@router.post("/{trend_id}/publish")
async def publish_happywan_trend(
    trend_id: int, body: TrendPublication, session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    _require_admin(user)
    public = await happywan_is_open(session)
    if not public:
        scope = active_canary()
        if scope is None or scope.trend_id != trend_id:
            raise HTTPException(403, "Публикация HappyWan пока не открыта. Черновик сохранён.")
    trend = await _lock_draft(session, trend_id)
    if not public and (trend.is_public or trend.status != PromptStatus.pending):
        raise HTTPException(409, "Тестовый сценарий должен оставаться неопубликованным.")
    revision = await stage_publication(
        session, trend_id, actor_id=user.id, recipe=body.recipe, expected_previous_revision=body.previous_revision,
    )
    if public:
        trend.status = PromptStatus.approved
        trend.is_public = True
    await session.commit()
    return {"id": trend_id, "revision": revision, "publication": body.recipe.public(), "private_canary": not public}


@router.get("/{trend_id}")
async def get_happywan_draft(
    trend_id: int, session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
) -> dict:
    _require_admin(user)
    trend = await session.scalar(select(UserPrompt).where(UserPrompt.id == trend_id, UserPrompt.model == HAPPYWAN_MODEL))
    if trend is None:
        raise HTTPException(404, "Черновик тренда HappyWan не найден.")
    publication = await session.scalar(
        select(HappyWanTrendPublication).where(HappyWanTrendPublication.trend_id == trend_id)
        .order_by(HappyWanTrendPublication.revision.desc()).limit(1),
    )
    return {"id": trend.id, "title": trend.title, "description": trend.description, "preview_url": trend.preview_url,
            "revision": publication.revision if publication else 0, "recipe": publication.recipe if publication else None,
            "category": trend_category(trend), "private": not trend.is_public}


@router.patch("/{trend_id}")
async def edit_happywan_card(
    trend_id: int, body: TrendDraft, session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    _require_admin(user)
    preview_url = _validate_preview_url(body.preview_url)
    title = body.title.strip()
    if len(title) < 3:
        raise HTTPException(422, "Название тренда слишком короткое.")
    trend = await _lock_draft(session, trend_id)
    try:
        category = await require_existing_trend_category(session, body.category)
    except ValueError as exc:
        raise HTTPException(422, "Не найдена категория трендов.") from exc
    trend.title = title
    trend.description = body.description.strip()
    trend.preview_url = preview_url
    trend.trend_category_id = category.id
    trend.tags = mirror_trend_category_tag(trend.tags or [], category.key)
    await session.commit()
    return {"ok": True}


@router.post("/{trend_id}/assets/{asset_id}/revoke")
async def revoke_happywan_grant(
    trend_id: int, asset_id: UUID, session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
) -> dict:
    _require_admin(user)
    await _lock_draft(session, trend_id, archived_allowed=True)
    row = await session.scalar(select(HappyWanTrendAsset).where(
        HappyWanTrendAsset.trend_id == trend_id, HappyWanTrendAsset.id == str(asset_id),
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, "Разрешение этого тренда не найдено.")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        row.revoked_by_user_id = user.id
    await session.commit()
    return {"ok": True}
