"""Signed narrow one-image reference API; real runtime is preparation-only."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_generation_read import AdmitInput, _admission_error, _job_view, _owned, _parse
from api.internal_identity import _error, authenticated_actor
from api.public_files import UPLOAD_ROOT
from core.config import settings
from db.canonical_generation import AdmissionError, admit_in
from db.canonical_photo_registry import allowed_models
from db.canonical_video_ref import (
    MODELS,
    cancel_in,
    owned_in,
    prepare_in,
    quote_ref_in,
    real_scope_allowed,
    view,
)
from db.canonical_video_ref_worker import VideoRefRuntime
from db.session import get_session

router = APIRouter(prefix="/internal/v1/generations/video-ref", include_in_schema=False)
UUID = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]
Model = Literal["happywan", "bytedance/seedance-2-5"]


class PrepareInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Model
    media_id: UUID
    request_key: str = Field(pattern=r"^[A-Za-z0-9_-]{16,128}$")


class RefQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Model
    media_id: UUID
    preparation_id: UUID
    prompt: str
    resolution: Literal["480p"]
    duration: int = Field(ge=4, le=4, strict=True)
    aspect_ratio: Literal["9:16"]
    generate_audio: bool = Field(strict=True)
    count: int = Field(ge=1, le=1, strict=True)


class EmptyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def get_video_ref_runtime() -> VideoRefRuntime | None:
    return None  # No auto-wiring; explicit private prep-only factory is separate.


def _runtime(runtime: VideoRefRuntime | None = Depends(get_video_ref_runtime)):
    if runtime is None:
        raise _error(503, "canonical_video_ref_unavailable")
    root = runtime.storage.storage.media_runtime.storage.root.resolve()
    public = UPLOAD_ROOT.resolve()
    if root.is_relative_to(public) or public.is_relative_to(root):
        raise _error(503, "canonical_video_ref_unavailable")
    return runtime


def _gate(actor, model=None, runtime=None):
    if not (
        settings.APIX_INTERNAL_LINK_ENABLED
        and settings.APIX_CANONICAL_VIDEO_REF_ENABLED
        and settings.APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED
        and settings.APIX_CANONICAL_GENERATION_ENABLED
        and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        and settings.APIX_CANONICAL_MEDIA_ENABLED
        and actor in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
        and actor in settings.APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS
        and (model is None or model in allowed_models(actor))
        and (runtime is None or real_scope_allowed(runtime.storage, actor))
    ):
        raise _error(404, "not_found")


def _safe_error(exc):
    if str(exc) in ("Preparation unavailable", "Private references unavailable"):
        return _error(404, "not_found")
    if str(exc) == "Preparation conflict":
        return _error(409, "preparation_conflict")
    if str(exc) == "Preparation expired":
        return _error(410, "preparation_expired")
    return _admission_error(exc)


@router.post("/preparations", status_code=202)
async def prepare(
    request: Request,
    principal=Depends(authenticated_actor),
    runtime=Depends(_runtime),
    session: AsyncSession = Depends(get_session),
):
    body = _parse(request, PrepareInput)
    _gate(principal[0], body.model, runtime)
    try:
        async with session.begin():
            return view(
                await prepare_in(
                    session,
                    runtime.storage,
                    subject=principal[0],
                    model=body.model,
                    media_id=body.media_id,
                    request_key=body.request_key,
                ),
                runtime.storage,
            )
    except AdmissionError as exc:
        raise _safe_error(exc) from None


async def _read(session, actor, runtime, **keys):
    _gate(actor, runtime=runtime)
    try:
        async with session.begin():
            row = await owned_in(session, subject=actor, **keys)
            _gate(actor, row.model, runtime)
            return view(row, runtime.storage)
    except AdmissionError as exc:
        raise _safe_error(exc) from None


@router.get("/preparations/by-request/{request_key}")
async def by_request(
    request_key: str,
    principal=Depends(authenticated_actor),
    runtime=Depends(_runtime),
    session: AsyncSession = Depends(get_session),
):
    return await _read(session, principal[0], runtime, request_key=request_key)


@router.get("/preparations/{preparation_id}")
async def get_preparation(
    preparation_id: str,
    principal=Depends(authenticated_actor),
    runtime=Depends(_runtime),
    session: AsyncSession = Depends(get_session),
):
    return await _read(session, principal[0], runtime, preparation_id=preparation_id)


@router.post("/preparations/{preparation_id}/cancel")
async def cancel(
    preparation_id: str,
    request: Request,
    principal=Depends(authenticated_actor),
    runtime=Depends(_runtime),
    session: AsyncSession = Depends(get_session),
):
    _gate(principal[0], runtime=runtime)
    _parse(request, EmptyInput)
    try:
        async with session.begin():
            row = await cancel_in(
                session,
                subject=principal[0],
                preparation_id=preparation_id,
                runtime=runtime.storage,
            )
            _gate(principal[0], row.model, runtime)
            return view(row, runtime.storage)
    except AdmissionError as exc:
        raise _safe_error(exc) from None


@router.post("/quote", status_code=201)
async def quote(
    request: Request,
    principal=Depends(authenticated_actor),
    runtime=Depends(_runtime),
    session: AsyncSession = Depends(get_session),
):
    body = _parse(request, RefQuoteInput)
    _gate(principal[0], body.model, runtime)
    if runtime.storage.real:
        raise _error(503, "canonical_video_ref_unavailable")
    if body.generate_audio:
        raise _error(422, "invalid_body")
    try:
        async with session.begin():
            row = await quote_ref_in(
                session,
                runtime.storage,
                subject=principal[0],
                model=body.model,
                media_id=body.media_id,
                preparation_id=body.preparation_id,
                prompt=body.prompt,
                enabled=True,
            )
            return {
                "quote_id": row.id,
                "model": body.model,
                "credits": str(row.credits),
                "expires_at": row.expires_at.isoformat(),
                "preparation_id": body.preparation_id,
                "media_id": body.media_id,
            }
    except AdmissionError as exc:
        raise _safe_error(exc) from None
    except ValueError:
        raise _error(422, "canonical_request_rejected") from None


@router.post("/admit", status_code=202)
async def admit(
    request: Request,
    principal=Depends(authenticated_actor),
    runtime=Depends(_runtime),
    session: AsyncSession = Depends(get_session),
):
    _gate(principal[0], runtime=runtime)
    if runtime.storage.real:
        raise _error(503, "canonical_video_ref_unavailable")
    body = _parse(request, AdmitInput)
    try:
        async with session.begin():
            row = await admit_in(
                session,
                subject=principal[0],
                quote_id=body.quote_id,
                request_key=body.request_key,
                enabled=True,
                permitted_models=MODELS.intersection(allowed_models(principal[0])),
                video_ref_runtime=runtime.storage,
            )
            receipt_id = row.id
        return _job_view(*(await _owned(session, principal[0], receipt_id)))
    except AdmissionError as exc:
        raise _safe_error(exc) from None
