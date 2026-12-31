"""Public approved trends via signed MAX-only read interface."""
from __future__ import annotations

import hashlib
import hmac

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import FileResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from api.internal_identity import (
    _cursor,
    _decode_cursor,
    _error,
    _identity,
    _media_path,
    _utc,
    authenticated_actor,
)
from core.config import settings
from core.trends import trend_kind
from db.models import PromptStatus, TrendCategory, User, UserPrompt
from db.session import get_session
from db.trend_category_repository import _prompt_matches_category

router = APIRouter(prefix="/internal/v1/trends", include_in_schema=False)


async def _gate(session, principal):
    if not (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_TRENDS_READ_ENABLED):
        raise _error(404, "not_found")
    identity = await _identity(session, principal[0])
    if identity:
        user = await session.get(User, identity.user_id)
        if not user or user.is_banned:
            raise _error(403, "unavailable")


def _visible():
    # Same join/visibility predicate as TG get_visible_trends, including
    # compatibility-window legacy category tags. Do not select private recipe.
    # For malformed legacy rows with multiple category tags, retain the
    # native detail route's first-category rule. In particular a visible
    # second tag may not bypass a hidden first category.
    tags = func.unnest(UserPrompt.tags).table_valued("tag", with_ordinality="ordinality").render_derived()
    normalized = func.lower(func.btrim(tags.c.tag))
    first_legacy_key = (
        select(func.btrim(func.substr(normalized, len("trend-category:") + 1)))
        .where(normalized.like("trend-category:%"))
        .order_by(tags.c.ordinality)
        .limit(1)
        .correlate(UserPrompt)
        .scalar_subquery()
    )
    return (
        select(UserPrompt, TrendCategory)
        .join(TrendCategory, _prompt_matches_category())
        .options(load_only(
            UserPrompt.id, UserPrompt.title, UserPrompt.description, UserPrompt.tags,
            UserPrompt.preview_url, UserPrompt.uses_count, UserPrompt.likes,
            UserPrompt.created_at,
        ), load_only(TrendCategory.key, TrendCategory.title))
        .where(
            UserPrompt.status == PromptStatus.approved,
            UserPrompt.is_public.is_(True),
            UserPrompt.tags.any("trend"),
            TrendCategory.is_visible.is_(True),
            or_(UserPrompt.trend_category_id.is_not(None), first_legacy_key == TrendCategory.key),
        )
    )


def _preview(prompt):
    for kind in ("image", "video"):
        local = _media_path(prompt.preview_url, kind)
        if local:
            return local, kind
    return None


def _card(prompt, category):
    preview = _preview(prompt)
    media = {"path": f"/internal/v1/trends/{prompt.id}/preview", "type": preview[1]} if preview else None
    return {
        "id": str(prompt.id),
        "kind": trend_kind(prompt),
        "category": category.key,
        "category_title": category.title,
        "title": prompt.title,
        "description": prompt.description,
        "created_at": _utc(prompt.created_at).isoformat(),
        "likes": int(prompt.likes or 0),
        "uses_count": int(prompt.uses_count or 0),
        "preview": media,
        "can_run": False,
    }


def _cursor_key(secret):
    return hmac.new(secret, b"apix-trends-cursor-v1", hashlib.sha256).digest()


@router.get("")
async def list_trends(
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = Query(None, max_length=400),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    await _gate(session, principal)
    stmt = _visible()
    secret = _cursor_key(principal[1])
    if cursor:
        dt, pid = _decode_cursor(secret, cursor)
        stmt = stmt.where(or_(UserPrompt.created_at < dt,
                              and_(UserPrompt.created_at == dt, UserPrompt.id < pid)))
    rows = (await session.execute(stmt.order_by(UserPrompt.created_at.desc(), UserPrompt.id.desc()).limit(limit + 1))).all()
    page = rows[:limit]
    next_cursor = _cursor(secret, page[-1][0].created_at, page[-1][0].id) if len(rows) > limit else None
    return {"items": [_card(prompt, category) for prompt, category in page], "next_cursor": next_cursor}


async def _get_visible(session, prompt_id):
    row = (await session.execute(_visible().where(UserPrompt.id == prompt_id))).one_or_none()
    if not row:
        raise _error(404, "not_found")
    return row


@router.get("/{prompt_id}")
async def trend(
    prompt_id: int = Path(gt=0, le=2**31 - 1),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    await _gate(session, principal)
    return _card(*(await _get_visible(session, prompt_id)))


@router.get("/{prompt_id}/preview")
async def trend_preview(
    prompt_id: int = Path(gt=0, le=2**31 - 1),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    await _gate(session, principal)
    prompt, _ = await _get_visible(session, prompt_id)
    preview = _preview(prompt)
    if not preview:
        raise _error(404, "not_found")
    path, mime = preview[0]
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
