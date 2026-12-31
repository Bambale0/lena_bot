"""Private NB2 edit API; explicit independently gated receipt runtime."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_generation_read import AdmitInput, _admission_error, _job_view, _owned, _parse
from api.internal_identity import _error, authenticated_actor
from api.public_files import UPLOAD_ROOT
from core.config import settings
from db.canonical_generation import AdmissionError, admit_in
from db.canonical_photo_edit import quote_edit_in
from db.canonical_photo_edit_worker import EditRuntime
from db.canonical_photo_registry import allowed_models
from db.session import get_session

router = APIRouter(prefix="/internal/v1/generations/photo-edit", include_in_schema=False)
MediaId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]


class EditQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Literal["nano-banana-2"]
    mode: Literal["image"]
    prompt: str
    quality: Literal["1K"]
    aspect_ratio: Literal["1:1"]
    count: int = Field(ge=1, le=1, strict=True)
    media_ids: list[MediaId] = Field(min_length=1, max_length=3)


def get_edit_runtime() -> EditRuntime | None:
    from api.canonical_photo_edit_runtime import build_edit_runtime
    return build_edit_runtime()


def _runtime(runtime: EditRuntime | None = Depends(get_edit_runtime)):
    if runtime is None:
        raise _error(503, "canonical_photo_edit_unavailable")
    root = runtime.storage.media_runtime.storage.root.resolve()
    public = UPLOAD_ROOT.resolve()
    if root.is_relative_to(public) or public.is_relative_to(root):
        raise _error(503, "canonical_photo_edit_unavailable")
    return runtime


def _gate(actor):
    if not (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_PHOTO_EDIT_ENABLED
            and settings.APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED
            and settings.APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED
            and settings.APIX_CANONICAL_GENERATION_ENABLED and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
            and settings.APIX_CANONICAL_MEDIA_ENABLED and actor in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
            and actor in settings.APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS
            and "nano-banana-2" in allowed_models(actor)):
        raise _error(404, "not_found")


def _safe_error(exc):
    if str(exc) == "Private references unavailable":
        return _error(404, "not_found")
    return _admission_error(exc)


@router.post("/quote", status_code=201)
async def quote(request: Request, principal=Depends(authenticated_actor),
                runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    body = _parse(request, EditQuoteInput)
    try:
        async with session.begin():
            row = await quote_edit_in(session, runtime.storage, subject=principal[0],
                                      prompt=body.prompt, media_ids=body.media_ids, enabled=True)
            result = {"quote_id": row.id, "model": body.model, "credits": str(row.credits),
                      "expires_at": row.expires_at.isoformat()}
        return result
    except AdmissionError as exc:
        raise _safe_error(exc) from None
    except ValueError:
        raise _error(422, "canonical_request_rejected") from None


@router.post("/admit", status_code=202)
async def admit(request: Request, principal=Depends(authenticated_actor),
                runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    _gate(principal[0])
    body = _parse(request, AdmitInput)
    try:
        async with session.begin():
            row = await admit_in(session, subject=principal[0], quote_id=body.quote_id,
                                 request_key=body.request_key, enabled=True,
                                 permitted_models={"nano-banana-2"}, edit_storage=runtime.storage)
            receipt_id = row.id
        return _job_view(*(await _owned(session, principal[0], receipt_id)))
    except AdmissionError as exc:
        raise _safe_error(exc) from None
