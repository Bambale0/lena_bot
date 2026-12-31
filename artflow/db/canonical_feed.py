"""Transactional foundation for common feed writers (not mounted).

The caller must supply an authenticated canonical users.id, never a body ID,
and own the transaction, including commitment/rollback. This module does not
fetch media, reserve credits, submit jobs or expose source prompt/references.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from db.feed_engagement import FeedEngagement
from db.models import Base, Generation, GenerationStatus, GenerationType, User


class CanonicalFeedRevision(Base):
    __tablename__ = "canonical_feed_revisions"
    __table_args__ = (
        CheckConstraint("revision > 0", name="ck_canonical_feed_revision_positive"),
    )

    generation_id: Mapped[int] = mapped_column(ForeignKey("generations.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)


class FeedNotFound(Exception):
    """Missing, unavailable or non-owned work (no existence disclosure)."""


class FeedForbidden(Exception):
    """Actor or publication policy does not permit the operation."""


class FeedConflict(Exception):
    """Conflicting generation revision; obtain a fresh quote/confirmation."""


@dataclass(frozen=True)
class PublicationState:
    id: int
    published: bool
    revision: int


@dataclass(frozen=True)
class LikeState:
    id: int
    liked: bool
    likes_count: int


def _check_bool(value: bool) -> None:
    if type(value) is not bool:
        raise ValueError("desired state must be a boolean")


def _check_revision(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("expected_revision must be a non-negative integer")


async def _require_actor(session: AsyncSession, actor_id: int) -> None:
    # Freeze account access state until the caller commits. The authenticated
    # adapter, not this function, resolves canonical identity.
    if type(actor_id) is not int or actor_id <= 0:
        raise FeedForbidden()
    found = await session.scalar(
        select(User.id).where(User.id == actor_id, User.is_banned.is_(False))
        .with_for_update(read=True)
    )
    if found is None:
        raise FeedForbidden()


async def _lock_generation(session: AsyncSession, generation_id: int) -> Generation:
    if type(generation_id) is not int or generation_id <= 0:
        raise FeedNotFound()
    row = await session.scalar(
        select(Generation).where(Generation.id == generation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise FeedNotFound()
    return row


def _require_ready(generation: Generation) -> None:
    if (
        generation.status != GenerationStatus.done
        or generation.gen_type not in (GenerationType.image, GenerationType.video)
        or not (generation.result_url or "").strip()
    ):
        raise FeedNotFound()


def _require_public_ready(generation: Generation) -> None:
    _require_ready(generation)
    if not generation.is_public_feed:
        raise FeedNotFound()


def _require_publishable(generation: Generation) -> None:
    _require_ready(generation)
    # Mini App policy: a derived/hidden-prompt photo is not publishable.
    # Video may be published even when derived; neither path exposes a recipe.
    if generation.gen_type == GenerationType.video:
        from core.canonical_private_edit import generation_has_private_refs
        if generation_has_private_refs(generation):
            raise FeedForbidden()
        return
    if generation.source_feed_gen_id is not None:
        raise FeedForbidden()
    if generation.input_params:
        try:
            payload = json.loads(generation.input_params)
        except (TypeError, ValueError):
            raise FeedForbidden() from None
        if not isinstance(payload, dict) or payload.get("hidden_prompt"):
            raise FeedForbidden()


async def _revision(session: AsyncSession, generation_id: int) -> int:
    result = await session.scalar(
        select(CanonicalFeedRevision.revision).where(
            CanonicalFeedRevision.generation_id == generation_id
        )
    )
    return result if result is not None else 0


async def set_publication(
    session: AsyncSession,
    *,
    actor_id: int,
    generation_id: int,
    published: bool,
    expected_revision: int,
    approved_media: Callable[[Generation], bool],
) -> PublicationState:
    """Set feed-only visibility; validate approved media on locked owner row.

    The adapter supplies the same local media validator as the works card.
    Unpublication is permitted even if the media no longer exists.
    """
    _check_bool(published)
    _check_revision(expected_revision)
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    if generation.user_id != actor_id:
        raise FeedNotFound()
    if published:
        _require_publishable(generation)
        if not approved_media(generation):
            raise FeedForbidden()
    revision = await _revision(session, generation.id)
    if generation.is_public_feed is published:
        return PublicationState(generation.id, published, revision)
    if revision != expected_revision:
        raise FeedConflict()
    generation.is_public_feed = published
    await session.flush()  # PostgreSQL trigger records the real transition.
    if not published:
        # Same locked transaction as visibility metadata and canonical revision.
        from db.feed_publication import revoke_feed_repeat
        await revoke_feed_repeat(session, generation.id)
        await session.flush()
    current = await _revision(session, generation.id)
    if current != revision + 1:
        # Fail closed if deployed schema/trigger is missing or inconsistent.
        raise RuntimeError("Canonical feed revision transition missing")
    return PublicationState(generation.id, published, current)


async def require_public_revision(
    session: AsyncSession, *, actor_id: int, generation_id: int, expected_revision: int,
) -> int:
    """Hold source lock through admission. The caller must enforce full lineage,
    recipe/grants, asset ownership, quote/tariff and idempotency as well.
    """
    _check_revision(expected_revision)
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    _require_public_ready(generation)
    current = await _revision(session, generation.id)
    if current != expected_revision:
        raise FeedConflict()
    return current


async def set_feed_like(
    session: AsyncSession, *, actor_id: int, generation_id: int, liked: bool,
) -> LikeState:
    """Serialize exact desired state. Keep historic denormalized count baseline."""
    _check_bool(liked)
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    _require_public_ready(generation)
    if liked:
        statement = (
            insert(FeedEngagement)
            .values(user_id=actor_id, generation_id=generation.id, action="like")
            .on_conflict_do_nothing(constraint="uq_feed_engagement_user_generation_action")
            .returning(FeedEngagement.id)
        )
        delta = 1
    else:
        statement = (
            delete(FeedEngagement)
            .where(
                FeedEngagement.user_id == actor_id,
                FeedEngagement.generation_id == generation.id,
                FeedEngagement.action == "like",
            )
            .returning(FeedEngagement.id)
        )
        delta = -1
    changed = (await session.execute(statement)).scalar_one_or_none() is not None
    if changed:
        generation.likes_count = max(0, generation.likes_count + delta)
        await session.flush()
    return LikeState(generation.id, liked, generation.likes_count)


@dataclass(frozen=True)
class ShareState:
    id: int
    shares_count: int


async def record_feed_share(
    session: AsyncSession, *, actor_id: int, generation_id: int,
) -> ShareState:
    """Record an explicit share once. Link assembly is an adapter operation."""
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    _require_public_ready(generation)
    statement = (
        insert(FeedEngagement)
        .values(user_id=actor_id, generation_id=generation.id, action="share")
        .on_conflict_do_nothing(constraint="uq_feed_engagement_user_generation_action")
        .returning(FeedEngagement.id)
    )
    if (await session.execute(statement)).scalar_one_or_none() is not None:
        generation.shares_count += 1
        await session.flush()
    return ShareState(generation.id, generation.shares_count)


async def read_publication(
    session: AsyncSession, *, actor_id: int, generation_id: int,
) -> PublicationState:
    """Owner-only status, including private works, without a recipe."""
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    if generation.user_id != actor_id:
        raise FeedNotFound()
    return PublicationState(generation.id, generation.is_public_feed, await _revision(session, generation.id))


async def read_public_revision(
    session: AsyncSession, *, actor_id: int, generation_id: int,
) -> int:
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    _require_public_ready(generation)
    return await _revision(session, generation.id)


async def read_feed_like(
    session: AsyncSession, *, actor_id: int, generation_id: int,
) -> LikeState:
    """Read linked viewer's state, never another account's engagement."""
    await _require_actor(session, actor_id)
    generation = await _lock_generation(session, generation_id)
    _require_public_ready(generation)
    found = await session.scalar(
        select(FeedEngagement.id).where(
            FeedEngagement.user_id == actor_id,
            FeedEngagement.generation_id == generation.id,
            FeedEngagement.action == "like",
        )
    )
    return LikeState(generation.id, found is not None, generation.likes_count)
