"""Private photo ingress. Large signed chunks use dedicated streaming auth."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from api.canonical_media_runtime import build_media_runtime
from api.internal_identity import _admit_request, _error, authenticated_actor, signing_bytes_digest
from api.public_files import UPLOAD_ROOT
from core.canonical_media_storage import IO_BYTES, MediaError
from core.config import settings
from db.canonical_media import (
    MediaRuntime,
    attach_chunk_in,
    check_chunk_in,
    commit_in,
    get_owned_in,
    media_view,
    start_in,
    status_in,
)
from db.session import get_session

router = APIRouter(prefix="/internal/v1/media", include_in_schema=False)
UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
CHUNK_PATH = re.compile(
    r"/internal/v1/media/uploads/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"/chunks/(?:0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])"
)


def get_media_runtime() -> MediaRuntime | None:
    # Flags alone remain insufficient: explicit private volume + limits.
    return build_media_runtime()


def _runtime(runtime: MediaRuntime | None = Depends(get_media_runtime)):
    if runtime is None:
        raise _error(503, "canonical_media_unavailable")
    public = UPLOAD_ROOT.resolve()
    root = runtime.storage.root.resolve()
    if root.is_relative_to(public) or public.is_relative_to(root):
        raise _error(503, "canonical_media_unavailable")
    return runtime


def _gate(actor):
    if not (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_MEDIA_ENABLED
            and actor in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS):
        raise _error(404, "not_found")


def _allowed_kinds(runtime):
    kinds = ["image"]
    if runtime.storage.av_probe is not None:
        if settings.APIX_CANONICAL_MEDIA_VIDEO_ENABLED:
            kinds.append("video")
        if settings.APIX_CANONICAL_MEDIA_AUDIO_ENABLED:
            kinds.append("audio")
    return tuple(kinds)


class UploadInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_key: str = Field(pattern=r"^[A-Za-z0-9_-]{16,128}$")
    size_bytes: int = Field(gt=0, le=2**63-1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: str = Field(pattern=r"^(?:image|video|audio)$")
    mime: str = Field(pattern=r"^(?:(?:image|video|audio)/[A-Za-z0-9!#$&^_.+-]{1,63}|application/octet-stream)$")


def _parse(request):
    def pairs(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("Duplicate field")
        return values

    try:
        body = UploadInput.model_validate(json.loads(request.state.canonical_body, object_pairs_hook=pairs))
        if body.mime != "application/octet-stream" and not body.mime.startswith(body.kind + "/"):
            raise ValueError("Media kind mismatch")
        return body
    except (ValueError, ValidationError, AttributeError):
        raise _error(422, "invalid_body") from None


def _safe_error(exc):
    return _error({
        "not_found": 404, "upload_conflict": 409, "upload_expired": 410,
        "storage_quota": 429, "storage_unavailable": 503,
        "invalid_body": 422, "invalid_media": 422, "media_integrity_failed": 422,
    }.get(exc.code, 503), exc.code)


async def _stream_actor(request: Request, session: AsyncSession = Depends(get_session)):
    """Authenticate claimed chunk digest before reading any byte; verify body later."""
    if not settings.APIX_INTERNAL_LINK_ENABLED:
        raise _error(404, "not_found")
    fields = ("x-apix-key-id", "x-apix-actor", "x-apix-timestamp", "x-apix-nonce",
              "x-apix-signature", "x-apix-body-sha256", "content-length")
    values = []
    for field in fields:
        found = request.headers.getlist(field)
        if len(found) != 1:
            raise _error(401, "unauthorized")
        values.append(found[0])
    key_id, actor, ts, nonce, sig, digest, length = values
    if not (re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key_id)
            and re.fullmatch(r"[1-9][0-9]{0,18}", actor) and int(actor) <= 2**63-1
            and re.fullmatch(r"[1-9][0-9]{0,10}", ts) and abs(time.time()-int(ts)) <= 60
            and re.fullmatch(r"[0-9a-f]{32}", nonce) and re.fullmatch(r"[0-9a-f]{64}", sig)
            and re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise _error(401, "unauthorized")
    configured = settings.APIX_INTERNAL_MAX_KEYS.get(key_id)
    secret = configured.get_secret_value().encode() if configured else b""
    if len(secret) < 32 or len(settings.APIX_INTERNAL_MAX_KEYS) > 4:
        raise _error(401, "unauthorized")
    try:
        raw = request.scope["raw_path"].decode("ascii")
    except (KeyError, UnicodeError):
        raise _error(401, "unauthorized") from None
    if request.method != "PUT" or not CHUNK_PATH.fullmatch(raw) or request.scope.get("query_string", b""):
        raise _error(403, "unavailable")
    expected = hmac.new(secret, signing_bytes_digest("PUT", raw, key_id, actor, ts, nonce, digest), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise _error(401, "unauthorized")
    _gate(int(actor))
    if (not re.fullmatch(r"[1-9][0-9]{0,6}", length) or int(length) > 2*1024*1024
            or request.headers.getlist("transfer-encoding")
            or request.headers.getlist("content-encoding") not in ([], ["identity"])):
        raise _error(422, "invalid_body")
    await _admit_request(session, key_id, int(actor), nonce, int(ts))
    return int(actor), digest, int(length)


@router.post("/uploads", status_code=201)
async def start(request: Request, principal=Depends(authenticated_actor),
                runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    body = _parse(request)
    try:
        async with session.begin():
            return await start_in(session, runtime, subject=principal[0], allowed_kinds=_allowed_kinds(runtime), **{**body.model_dump(), "mime": body.mime.lower()})
    except MediaError as exc:
        raise _safe_error(exc) from None


@router.get("/uploads/{upload_id}")
async def status(upload_id: str = Path(pattern=UUID), principal=Depends(authenticated_actor),
                 runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    try:
        async with session.begin():
            return await status_in(session, subject=principal[0], upload_id=upload_id, allowed_kinds=_allowed_kinds(runtime))
    except MediaError as exc:
        raise _safe_error(exc) from None


@router.put("/uploads/{upload_id}/chunks/{index}")
async def put_chunk(request: Request, upload_id: str = Path(pattern=UUID),
                    index: int = Path(ge=0, le=255), principal=Depends(_stream_actor),
                    runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    actor, digest, length = principal
    if length > runtime.chunk_bytes:
        raise _error(422, "invalid_body")
    try:
        # Validate before reading body; release DB locks during network I/O.
        async with session.begin():
            await check_chunk_in(session, subject=actor, upload_id=upload_id, index=index, length=length, allowed_kinds=_allowed_kinds(runtime))
        async with runtime.storage.stage_chunk(upload_id, size_bytes=length, sha256=digest,
                source=request.stream(), timeout_seconds=runtime.chunk_timeout_seconds) as staged:
            async with session.begin():
                return await attach_chunk_in(session, subject=actor, upload_id=upload_id, index=index, staged=staged, allowed_kinds=_allowed_kinds(runtime))
    except MediaError as exc:
        raise _safe_error(exc) from None
    except ClientDisconnect:
        raise _error(422, "media_integrity_failed") from None
    except TimeoutError:
        raise _error(408, "upload_timeout") from None


@router.post("/uploads/{upload_id}/commit")
async def commit(upload_id: str = Path(pattern=UUID), principal=Depends(authenticated_actor),
                 runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    try:
        async with session.begin():
            view, chunks = await commit_in(session, runtime, subject=principal[0], upload_id=upload_id, allowed_kinds=_allowed_kinds(runtime))
        # Exact temporary chunk bytes only, after durable receipt. No objects
        # or unrelated staging files removed. Retry on repeated commit.
        await asyncio.to_thread(runtime.storage.discard_committed_chunks, upload_id, chunks)
        return view
    except MediaError as exc:
        raise _safe_error(exc) from None


@router.get("/{media_id}")
async def metadata(media_id: str = Path(pattern=UUID), principal=Depends(authenticated_actor),
                   runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    try:
        async with session.begin():
            return media_view(await get_owned_in(session, subject=principal[0], media_id=media_id, allowed_kinds=_allowed_kinds(runtime)))
    except MediaError as exc:
        raise _safe_error(exc) from None


@router.get("/{media_id}/download")
async def download(media_id: str = Path(pattern=UUID), principal=Depends(authenticated_actor),
                   runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    file = None
    try:
        async with session.begin():
            row = await get_owned_in(session, subject=principal[0], media_id=media_id, allowed_kinds=_allowed_kinds(runtime))
            file = await asyncio.to_thread(runtime.storage.open_verified, row.user_id, row.sha256, row.size_bytes)
            mime, length = row.mime, row.size_bytes
    except MediaError as exc:
        if file:
            file.close()
        raise _safe_error(exc) from None
    except BaseException:
        if file:
            file.close()
        raise

    def stream():
        try:
            while chunk := file.read(IO_BYTES):
                yield chunk
        finally:
            file.close()

    return StreamingResponse(stream(), media_type=mime, headers={
        "Content-Length": str(length), "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })
