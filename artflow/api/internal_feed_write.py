"""Canonical linked-account feed writes, independently disabled by default."""
import json
from dataclasses import asdict

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_identity import _error, _public_media, authenticated_actor
from core.config import settings
from db.canonical_feed import (
    FeedConflict,
    FeedForbidden,
    FeedNotFound,
    read_feed_like,
    read_public_revision,
    read_publication,
    record_feed_share,
    set_feed_like,
    set_publication,
)
from db.models import PlatformIdentity
from db.session import get_session

router = APIRouter(prefix="/internal/v1/feed", include_in_schema=False)


class PublicationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    published: bool
    expected_revision: int = Field(ge=0, le=2**63 - 1)


class LikeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    liked: bool


def _parse(request, schema):
    def pairs(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("Duplicate field")
        return values

    try:
        return schema.model_validate(json.loads(request.state.canonical_body, object_pairs_hook=pairs))
    except (ValueError, ValidationError, AttributeError):
        raise _error(422, "invalid_body") from None


async def _perform(session, principal, operation, generation_id, **kwargs):
    if not (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_FEED_WRITE_ENABLED):
        raise _error(404, "not_found")
    try:
        async with session.begin():
            actor_id = await session.scalar(
                select(PlatformIdentity.user_id).where(
                    PlatformIdentity.platform == "max", PlatformIdentity.subject == principal[0],
                ).with_for_update(read=True)
            )
            if actor_id is None:
                raise FeedNotFound()
            return await operation(session, actor_id=actor_id, generation_id=generation_id, **kwargs)
    except FeedForbidden:
        raise _error(403, "forbidden") from None
    except FeedNotFound:
        raise _error(404, "not_found") from None
    except FeedConflict:
        raise _error(409, "feed_revision_conflict") from None


@router.put("/{generation_id}/publication")
async def publication(request: Request, generation_id: int = Path(gt=0, le=2**31 - 1),
                      principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    body = _parse(request, PublicationInput)
    return asdict(await _perform(
        session, principal, set_publication, generation_id,
        approved_media=lambda generation: bool(_public_media(generation)), **body.model_dump(),
    ))


@router.get("/{generation_id}/publication")
async def publication_status(generation_id: int = Path(gt=0, le=2**31 - 1),
                             principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    return asdict(await _perform(session, principal, read_publication, generation_id))


@router.get("/{generation_id}/like")
async def like_status(generation_id: int = Path(gt=0, le=2**31 - 1),
                      principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    return asdict(await _perform(session, principal, read_feed_like, generation_id))


@router.put("/{generation_id}/like")
async def like(request: Request, generation_id: int = Path(gt=0, le=2**31 - 1),
               principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    body = _parse(request, LikeInput)
    return asdict(await _perform(session, principal, set_feed_like, generation_id, **body.model_dump()))


@router.post("/{generation_id}/share")
async def share(generation_id: int = Path(gt=0, le=2**31 - 1),
                principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    # Intentional counter-only operation, no external post or generated link.
    return asdict(await _perform(session, principal, record_feed_share, generation_id))


@router.get("/{generation_id}/revision")
async def revision(generation_id: int = Path(gt=0, le=2**31 - 1),
                   principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    value = await _perform(session, principal, read_public_revision, generation_id)
    return {"id": generation_id, "revision": value}
