"""Owner-scoped canonical private media transaction operations."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, select

from core.canonical_media_storage import MediaError, PrivatePhotoStorage
from db.canonical_generation import AdmissionError, _linked_owner
from db.canonical_media_models import (
    CanonicalMediaChunk,
    CanonicalMediaObject,
    CanonicalMediaUpload,
)


@dataclass(frozen=True)
class MediaRuntime:
    storage: PrivatePhotoStorage
    chunk_bytes: int
    max_object_bytes: int
    max_active_owner: int
    max_active_global: int
    max_reserved_bytes: int
    max_owner_bytes: int
    ttl_seconds: int
    chunk_timeout_seconds: int

    def __post_init__(self):
        values = (self.chunk_bytes, self.max_object_bytes, self.max_active_owner, self.max_active_global,
                  self.max_reserved_bytes, self.max_owner_bytes, self.ttl_seconds, self.chunk_timeout_seconds)
        if (any(type(value) is not int for value in values)
                or not 1 <= self.chunk_bytes <= 2 * 1024 * 1024
                or not self.chunk_bytes <= self.max_object_bytes <= self.max_reserved_bytes
                or self.max_owner_bytes < self.max_object_bytes or self.max_active_owner < 1
                or self.max_active_global < self.max_active_owner or not 1 <= self.ttl_seconds <= 3600
                or not 1 <= self.chunk_timeout_seconds <= self.ttl_seconds
                or (self.max_object_bytes + self.chunk_bytes - 1) // self.chunk_bytes > 256):
            raise ValueError("Invalid bounded upload runtime")


def _now():
    return datetime.now(timezone.utc)


async def _owner(session, subject):
    if session.get_bind().dialect.name != "postgresql":
        raise MediaError("storage_unavailable")
    try:
        return await _linked_owner(session, subject)
    except AdmissionError:
        raise MediaError("not_found") from None


async def _upload(session, subject, upload_id, allowed_kinds=("image",)):
    identity, user = await _owner(session, subject)
    row = await session.scalar(select(CanonicalMediaUpload).where(
        CanonicalMediaUpload.id == upload_id,
        CanonicalMediaUpload.identity_id == identity,
        CanonicalMediaUpload.user_id == user.id,
    ).with_for_update())
    if not row or row.kind not in allowed_kinds:
        raise MediaError("not_found")
    return row, user.id


def _active(row):
    if row.state != "active":
        raise MediaError("upload_conflict")
    if row.expires_at <= _now():
        raise MediaError("upload_expired")


def media_view(row):
    view = {"media_id": row.id, "kind": row.kind, "mime": row.mime, "size_bytes": row.size_bytes,
            "sha256": row.sha256, "width": row.width, "height": row.height}
    if row.kind != "image":
        view.update(duration_ms=row.duration_ms, metadata_version=row.metadata_version)
    return view


async def _chunks(session, row):
    return (await session.execute(select(CanonicalMediaChunk.chunk_index, CanonicalMediaChunk.sha256,
        CanonicalMediaChunk.size_bytes).where(CanonicalMediaChunk.upload_id == row.id)
        .order_by(CanonicalMediaChunk.chunk_index))).all()


async def _view(session, row):
    if row.state == "complete":
        obj = await session.get(CanonicalMediaObject, row.media_id)
        if not obj or obj.user_id != row.user_id:
            raise MediaError("storage_unavailable")
        return {"upload_id": row.id, "state": "complete", "media": media_view(obj)}
    _active(row)
    chunks = await _chunks(session, row)
    return {"upload_id": row.id, "state": row.state, "chunk_bytes": row.chunk_bytes,
            "size_bytes": row.size_bytes, "expires_at": row.expires_at.isoformat(),
            "received": [{"index": i, "sha256": digest} for i, digest, _ in chunks]}


async def start_in(session, runtime, *, subject, request_key, size_bytes, sha256, kind, mime, allowed_kinds=("image",)):
    if session.get_bind().dialect.name != "postgresql":
        raise MediaError("storage_unavailable")
    if kind not in allowed_kinds:
        raise MediaError("not_found")
    if kind != "image" and runtime.storage.av_probe is None:
        raise MediaError("storage_unavailable")
    if size_bytes > runtime.max_object_bytes:
        raise MediaError("storage_quota")
    # Serialize admission quota, not network or file transfer.
    await session.execute(select(func.pg_advisory_xact_lock(712026, 1)))
    identity, user = await _owner(session, subject)
    existing = await session.scalar(select(CanonicalMediaUpload).where(
        CanonicalMediaUpload.identity_id == identity, CanonicalMediaUpload.request_key == request_key,
    ).with_for_update())
    if existing:
        if (existing.user_id, existing.sha256, existing.size_bytes, existing.kind, existing.mime) != (
            user.id, sha256, size_bytes, kind, mime,
        ):
            raise MediaError("upload_conflict")
        return await _view(session, existing)
    active = (CanonicalMediaUpload.state == "active", CanonicalMediaUpload.expires_at > _now())
    count, reserved = (await session.execute(select(func.count(), func.coalesce(func.sum(CanonicalMediaUpload.size_bytes), 0)).where(*active))).one()
    owner_count, owner_reserved = (await session.execute(select(func.count(), func.coalesce(func.sum(CanonicalMediaUpload.size_bytes), 0)).where(*active, CanonicalMediaUpload.user_id == user.id))).one()
    stored = await session.scalar(select(func.coalesce(func.sum(CanonicalMediaObject.size_bytes), 0)).where(CanonicalMediaObject.user_id == user.id))
    if (count >= runtime.max_active_global or owner_count >= runtime.max_active_owner
            or reserved + size_bytes > runtime.max_reserved_bytes
            or stored + owner_reserved + size_bytes > runtime.max_owner_bytes):
        raise MediaError("storage_quota")
    # Reserve for staged bytes + one full assembly copy.
    runtime.storage.check_space(2 * (reserved + size_bytes))
    row = CanonicalMediaUpload(id=str(uuid4()), identity_id=identity, user_id=user.id,
                               request_key=request_key, sha256=sha256, size_bytes=size_bytes,
                               kind=kind, mime=mime, chunk_bytes=runtime.chunk_bytes, state="active",
                               expires_at=_now()+timedelta(seconds=runtime.ttl_seconds))
    session.add(row)
    await session.flush()
    return await _view(session, row)


async def status_in(session, *, subject, upload_id, allowed_kinds=("image",)):
    row, _ = await _upload(session, subject, upload_id, allowed_kinds)
    return await _view(session, row)


def _expected_chunk(row, index, length):
    _active(row)
    if type(index) is not int or index < 0 or index * row.chunk_bytes >= row.size_bytes:
        raise MediaError("invalid_body")
    if length != min(row.chunk_bytes, row.size_bytes-index*row.chunk_bytes):
        raise MediaError("media_integrity_failed")


async def check_chunk_in(session, *, subject, upload_id, index, length, allowed_kinds=("image",)):
    row, _ = await _upload(session, subject, upload_id, allowed_kinds)
    _expected_chunk(row, index, length)


async def attach_chunk_in(session, *, subject, upload_id, index, staged, allowed_kinds=("image",)):
    row, _ = await _upload(session, subject, upload_id, allowed_kinds)
    _expected_chunk(row, index, staged.size_bytes)
    existing = await session.get(CanonicalMediaChunk, (row.id, index))
    if existing and (existing.sha256 != staged.sha256 or existing.size_bytes != staged.size_bytes):
        raise MediaError("upload_conflict")
    # Bounded <=2 MiB file validation. Keep descriptor lifetime in this task;
    # cancellation must not close a dirfd still used by a background thread.
    staged.publish(index)
    if not existing:
        session.add(CanonicalMediaChunk(upload_id=row.id, chunk_index=index,
                   sha256=staged.sha256, size_bytes=staged.size_bytes))
        await session.flush()
    return {"index": index, "sha256": staged.sha256}


async def commit_in(session, runtime, *, subject, upload_id, allowed_kinds=("image",)):
    row, owner_id = await _upload(session, subject, upload_id, allowed_kinds)
    chunks = await _chunks(session, row)
    if row.state == "complete":
        view = await _view(session, row)
        obj = view["media"]
        file = await asyncio.to_thread(runtime.storage.open_verified, owner_id, obj["sha256"], obj["size_bytes"])
        file.close()
        return view, chunks
    _active(row)
    count = (row.size_bytes + row.chunk_bytes - 1) // row.chunk_bytes
    if len(chunks) != count:
        raise MediaError("upload_conflict")
    for pos, (index, _, length) in enumerate(chunks):
        if index != pos or length != min(row.chunk_bytes, row.size_bytes-pos*row.chunk_bytes):
            raise MediaError("media_integrity_failed")
    info = await asyncio.to_thread(runtime.storage.commit, upload_id=row.id, owner_id=owner_id,
                                   size_bytes=row.size_bytes, sha256=row.sha256, mime=row.mime, chunks=chunks, kind=row.kind)
    # Account row locked above; owner+digest unique constraint fences races.
    obj = await session.scalar(select(CanonicalMediaObject).where(
        CanonicalMediaObject.user_id == owner_id, CanonicalMediaObject.sha256 == row.sha256,
    ).with_for_update())
    if obj:
        if (obj.size_bytes, obj.kind, obj.mime, obj.width, obj.height, obj.duration_ms, obj.metadata_version) != (row.size_bytes, row.kind, info.mime, info.width, info.height, info.duration_ms, info.metadata_version):
            raise MediaError("media_integrity_failed")
    else:
        obj = CanonicalMediaObject(id=str(uuid4()), user_id=owner_id, sha256=row.sha256,
                                   size_bytes=row.size_bytes, kind=row.kind, mime=info.mime,
                                   width=info.width, height=info.height, duration_ms=info.duration_ms, metadata_version=info.metadata_version)
        session.add(obj)
        await session.flush()
    row.state = "complete"
    row.media_id = obj.id
    await session.flush()
    return await _view(session, row), chunks


async def get_owned_in(session, *, subject, media_id, allowed_kinds=("image",)):
    _, user = await _owner(session, subject)
    row = await session.scalar(select(CanonicalMediaObject).where(
        CanonicalMediaObject.id == media_id, CanonicalMediaObject.user_id == user.id,
    ))
    if not row or row.kind not in allowed_kinds:
        raise MediaError("not_found")
    return row


async def resolve_owned_refs_in(session, *, subject, media_ids, max_items, allowed_kinds=("image",)):
    """Future reviewed provider variants only; preserves duplicate slots/order."""
    if (not isinstance(media_ids, list) or not 0 <= len(media_ids) <= max_items
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f-]{36}", item) for item in media_ids)):
        raise MediaError("invalid_body")
    _, user = await _owner(session, subject)
    rows = (await session.scalars(select(CanonicalMediaObject).where(
        CanonicalMediaObject.id.in_(set(media_ids)), CanonicalMediaObject.user_id == user.id, CanonicalMediaObject.kind.in_(allowed_kinds),
    ).with_for_update(read=True))).all() if media_ids else []
    by_id = {row.id: row for row in rows}
    if any(item not in by_id for item in media_ids):
        raise MediaError("not_found")
    return [media_view(by_id[item]) for item in media_ids]
