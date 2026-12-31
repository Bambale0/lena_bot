"""Native HappyWan feed revocation shared by legacy and canonical writers."""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Generation


async def revoke_feed_repeat(session: AsyncSession, gen_id: int) -> None:
    # The update holds the source lock until commit. Re-sharing must never
    # reactivate an older consent or an outstanding confirmation.
    from db.models import HappyWanFeedRevision

    latest = await session.scalar(select(HappyWanFeedRevision).where(
        HappyWanFeedRevision.generation_id == gen_id,
    ).order_by(HappyWanFeedRevision.revision.desc()).limit(1))
    if latest and latest.recipe is None and not (latest.grants or {}).get("_feed_unpublished"):
        # An explicit opt-out must survive later publication toggles.
        return
    gen = await session.get(Generation, gen_id)
    if gen is None or gen.model != "happywan":
        return

    # Reserve the current virtual revision before revoking it. Later
    # republication starts a new replacement-only revision, never old grants.
    revision = 2 if latest is None else latest.revision + (1 if latest.recipe else 2)
    session.add(HappyWanFeedRevision(generation_id=gen_id, owner_id=gen.user_id,
                                     revision=revision, recipe=None, grants={"_feed_unpublished": True}))
