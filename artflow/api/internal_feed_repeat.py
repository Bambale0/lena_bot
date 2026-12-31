"""Default-off signed canonical paid repeat; exact source recipe only."""
from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_generation_read import AdmitInput, _admission_error, _job_view, _owned, _parse
from api.internal_identity import _error, authenticated_actor
from core.config import settings
from db.canonical_generation import AdmissionError, _receipt_credits, admit_in
from db.canonical_photo_registry import allowed_models
from db.canonical_repeat import quote_repeat_in, repeat_availability_in
from db.session import get_session

router = APIRouter(prefix="/internal/v1/feed", include_in_schema=False)


class RepeatQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0, le=2**63 - 1)


def _gate(actor):
    if not (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_REPEAT_ENABLED
            and settings.APIX_CANONICAL_GENERATION_ENABLED and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
            and "nano-banana-2" in allowed_models(actor)):
        raise _error(404, "not_found")


def _safe_error(exc):
    if str(exc) == "Source unavailable":
        return _error(404, "not_found")
    if str(exc) == "Source revision changed":
        return _error(409, "feed_revision_conflict")
    return _admission_error(exc)


@router.get("/{source_id}/repeat/availability")
async def availability(
    source_id: int = Path(gt=0, le=2**31 - 1),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _gate(principal[0])
    try:
        async with session.begin():
            return await repeat_availability_in(session, subject=principal[0], source_id=source_id, enabled=True)
    except AdmissionError as exc:
        raise _safe_error(exc) from None


@router.post("/{source_id}/repeat/quote", status_code=201)
async def quote(
    request: Request,
    source_id: int = Path(gt=0, le=2**31 - 1),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _gate(principal[0])
    body = _parse(request, RepeatQuoteInput)
    try:
        async with session.begin():
            row = await quote_repeat_in(session, subject=principal[0], source_id=source_id,
                                        expected_revision=body.expected_revision, enabled=True)
            result = {"quote_id": row.id, "model": "nano-banana-2", "credits": _receipt_credits(row.credits, "nano-banana-2"),
                      "expires_at": row.expires_at.isoformat(), "source_id": source_id,
                      "source_revision": body.expected_revision}
        return result
    except AdmissionError as exc:
        raise _safe_error(exc) from None
    except ValueError:
        raise _error(422, "canonical_request_rejected") from None


@router.post("/{source_id}/repeat/admit", status_code=202)
async def admit(
    request: Request,
    source_id: int = Path(gt=0, le=2**31 - 1),
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _gate(principal[0])
    body = _parse(request, AdmitInput)
    try:
        async with session.begin():
            row = await admit_in(session, subject=principal[0], quote_id=body.quote_id,
                                 request_key=body.request_key, enabled=True, repeat_source_id=source_id,
                                 permitted_models={"nano-banana-2"})
            receipt_id = row.id
        return _job_view(*(await _owned(session, principal[0], receipt_id)))
    except AdmissionError as exc:
        raise _safe_error(exc) from None
