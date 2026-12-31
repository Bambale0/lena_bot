"""Private canonical history read. Same signed actor, no provider/recipe fields."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import FileResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from api.internal_identity import (
    _decimal,
    _error,
    _identity,
    _public_media,
    _utc,
    authenticated_actor,
)
from db.canonical_feed import (
    CanonicalFeedRevision,
    FeedForbidden,
    FeedNotFound,
    _require_publishable,
)
from db.models import Generation, GenerationStatus, GenerationType, User
from db.session import get_session

router = APIRouter(prefix="/internal/v1", include_in_schema=False)
_ALLOWED_MEDIA = (GenerationType.image, GenerationType.video)


def _signed_cursor(secret, actor, identity_id, dt, gen_id):
    body = (
        base64.urlsafe_b64encode(
            json.dumps([_utc(dt).isoformat(), gen_id], separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    domain = f"works-v1:{actor}:{identity_id}:{body}".encode()
    return body + "." + hmac.new(secret, domain, hashlib.sha256).hexdigest()


def _decode_cursor(secret, actor, identity_id, cursor):
    try:
        body, digest = cursor.split(".")
        domain = f"works-v1:{actor}:{identity_id}:{body}".encode()
        if not hmac.compare_digest(digest, hmac.new(secret, domain, hashlib.sha256).hexdigest()):
            raise ValueError
        dt, gid = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        dt = datetime.fromisoformat(dt)
        if dt.tzinfo is None or type(gid) is not int or not 0 < gid < 2**31:
            raise ValueError
        return dt, gid
    except (ValueError, TypeError, UnicodeError, OverflowError):
        raise _error(422, "invalid_cursor") from None


async def _owner(session, actor):
    identity = await _identity(session, actor)
    user = await session.get(User, identity.user_id) if identity else None
    if not identity or not user or user.is_banned:
        raise _error(404, "not_found")
    return identity, user.id


def _media(gen):
    return (
        _public_media(gen)
        if gen.status == GenerationStatus.done and gen.gen_type in _ALLOWED_MEDIA
        else {}
    )


def _publishable(gen, media):
    if not media:
        return False
    try:
        _require_publishable(gen)
    except (FeedForbidden, FeedNotFound):
        return False
    return True


def _card(gen, revision):
    media = _media(gen)
    return {
        "work_id": str(gen.id),
        "kind": gen.gen_type.value,
        "model": gen.model,
        "status": gen.status.value,
        "credits": _decimal(gen.credits_spent),
        "created_at": _utc(gen.created_at).isoformat(),
        "finished_at": _utc(gen.finished_at).isoformat() if gen.finished_at else None,
        "is_public": gen.is_public_feed,
        "can_publish": _publishable(gen, media),
        "publication_revision": int(revision),
        "media": [
            {"path": f"/internal/v1/works/{gen.id}/media/{i}", "type": gen.gen_type.value}
            for i in media
        ],
    }


@router.get("/works")
async def works(
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = Query(None, max_length=400),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    actor, secret = principal
    identity, owner = await _owner(session, actor)
    # Do not retrieve the prompt, task ID, error or unrelated private columns.
    # input_params/source_feed_gen_id are only read on owned rows to reuse the
    # established publication eligibility check, never returned.
    stmt = (
        select(Generation, func.coalesce(CanonicalFeedRevision.revision, 0))
        .options(
            load_only(
                Generation.id,
                Generation.created_at,
                Generation.finished_at,
                Generation.gen_type,
                Generation.model,
                Generation.status,
                Generation.credits_spent,
                Generation.result_url,
                Generation.result_urls,
                Generation.is_public_feed,
                Generation.source_feed_gen_id,
                Generation.input_params,
            )
        )
        .outerjoin(CanonicalFeedRevision, CanonicalFeedRevision.generation_id == Generation.id)
        .where(Generation.user_id == owner)
    )
    if cursor:
        dt, gid = _decode_cursor(secret, actor, identity.id, cursor)
        stmt = stmt.where(
            or_(Generation.created_at < dt, and_(Generation.created_at == dt, Generation.id < gid))
        )
    rows = (
        await session.execute(
            stmt.order_by(Generation.created_at.desc(), Generation.id.desc()).limit(limit + 1)
        )
    ).all()
    page = rows[:limit]
    return {
        "items": [_card(gen, revision) for gen, revision in page],
        "next_cursor": _signed_cursor(
            secret, actor, identity.id, page[-1][0].created_at, page[-1][0].id
        )
        if len(rows) > limit
        else None,
    }


@router.get("/works/{work_id}/media/{index}")
async def work_media(
    work_id: int = Path(gt=0, le=2**31 - 1),
    index: int = Path(ge=0, lt=6),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _, owner = await _owner(session, principal[0])
    gen = await session.scalar(
        select(Generation)
        .options(
            load_only(
                Generation.id,
                Generation.gen_type,
                Generation.status,
                Generation.result_url,
                Generation.result_urls,
            )
        )
        .where(Generation.id == work_id, Generation.user_id == owner)
    )
    if not gen:
        raise _error(404, "not_found")
    media = _media(gen)
    if index not in media:
        raise _error(404, "not_found")
    path, mime = media[index]
    return FileResponse(
        path,
        media_type=mime,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
