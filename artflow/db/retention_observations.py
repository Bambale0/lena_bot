"""Forward-only owner-scoped observations; never a retirement allowlist."""
from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from db.models import Base

publication_events = sa.Table(
    "retention_publication_observations", Base.metadata,
    sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("generation_id", sa.Integer, nullable=False),
    sa.Column("owner_id", sa.Integer, nullable=False),
    sa.Column("event", sa.String(12), nullable=False),
    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
    sa.CheckConstraint("event IN ('published', 'withdrawn')", name="ck_retention_obs_publication_event"),
    sa.Index("ix_retention_obs_publication_generation_event", "generation_id", "owner_id", "id"),
)

upload_receipts = sa.Table(
    "retention_owned_upload_receipts", Base.metadata,
    sa.Column("path_key", sa.String(160), primary_key=True),
    sa.Column("owner_id", sa.Integer, nullable=False),
    sa.Column("producer", sa.String(24), nullable=False),
    sa.Column("sha256", sa.String(64), nullable=False),
    sa.Column("byte_size", sa.BigInteger, nullable=False),
    sa.Column("device", sa.BigInteger, nullable=False),
    sa.Column("inode", sa.BigInteger, nullable=False),
    sa.Column("mtime_ns", sa.BigInteger, nullable=False),
    sa.Column("ctime_ns", sa.BigInteger, nullable=False),
    sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
    sa.CheckConstraint("byte_size > 0", name="ck_retention_upload_positive_size"),
    sa.CheckConstraint("producer = 'web_owned_upload_v1'", name="ck_retention_upload_producer"),
    sa.Index("ix_retention_upload_owner_time", "owner_id", "recorded_at"),
)


@dataclass(frozen=True)
class UploadReceipt:
    path_key: str
    sha256: str
    byte_size: int
    device: int
    inode: int
    mtime_ns: int
    ctime_ns: int


def observation_runtime_status() -> str:
    """No personal values in operational status; no public endpoint."""
    if not settings.MEDIA_RETENTION_OBSERVATION_ENABLED:
        return "disabled"
    if settings.MEDIA_RETENTION_OBSERVATION_OWNER_ID <= 0:
        return "invalid_owner_scope"
    return "scoped"


def observation_enabled_for(owner_id: int) -> bool:
    return (
        observation_runtime_status() == "scoped"
        and owner_id > 0
        and owner_id == settings.MEDIA_RETENTION_OBSERVATION_OWNER_ID
    )


async def observe_publication(session: AsyncSession, generation_id: int, owner_id: int, *, published: bool) -> None:
    # Must run under the same generation-row update transaction. Do not write
    # timestamps for older rows/read operations or expose these to other owners.
    if observation_enabled_for(owner_id):
        await session.execute(publication_events.insert().values(
            generation_id=generation_id, owner_id=owner_id,
            event="published" if published else "withdrawn",
        ))


async def observe_upload(session: AsyncSession, owner_id: int, receipt: UploadReceipt) -> None:
    if not observation_enabled_for(owner_id):
        raise ValueError("observation scope changed")
    await session.execute(upload_receipts.insert().values(
        owner_id=owner_id, producer="web_owned_upload_v1",
        path_key=receipt.path_key, sha256=receipt.sha256, byte_size=receipt.byte_size,
        device=receipt.device, inode=receipt.inode, mtime_ns=receipt.mtime_ns, ctime_ns=receipt.ctime_ns,
    ))


async def shadow_owner_summary(session: AsyncSession, owner_id: int) -> dict:
    """Bounded owner-only counters and verified first/latest observations.

    First observed publication is NOT lifetime first, and absence is not never
    published. This function does not authorize removal or read media bytes.
    """
    if not observation_enabled_for(owner_id):
        return {"enabled": False, "lifetime_publication_known": False}
    condition = publication_events.c.owner_id == owner_id
    publications = publication_events.c.event == "published"
    p = await session.execute(sa.select(
        sa.func.count().label("events"),
        sa.func.min(publication_events.c.observed_at).filter(publications).label("first_observed_publication"),
        sa.func.max(publication_events.c.observed_at).filter(publications).label("latest_observed_publication"),
    ).where(condition))
    r = await session.execute(sa.select(
        sa.func.count().label("recorded_uploads"),
        sa.func.coalesce(sa.func.sum(upload_receipts.c.byte_size), 0).label("observed_bytes"),
    ).where(upload_receipts.c.owner_id == owner_id))
    return {**dict(p.mappings().one()), **dict(r.mappings().one()), "enabled": True, "lifetime_publication_known": False}


async def shadow_generation_history(session: AsyncSession, owner_id: int, generation_id: int) -> dict:
    """Owner-only per-generation times; historical completeness remains unknown."""
    if not observation_enabled_for(owner_id) or generation_id <= 0:
        return {"enabled": False, "lifetime_publication_known": False}
    table = publication_events.c
    events = await session.execute(sa.select(
        sa.func.min(table.observed_at).filter(table.event == "published").label("first_observed_publication"),
        sa.func.max(table.observed_at).filter(table.event == "published").label("latest_observed_publication"),
        sa.func.max(table.observed_at).filter(table.event == "withdrawn").label("latest_observed_withdrawal"),
    ).where(table.owner_id == owner_id, table.generation_id == generation_id))
    return {**dict(events.mappings().one()), "enabled": True, "lifetime_publication_known": False}
