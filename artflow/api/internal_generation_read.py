"""Signed canonical NB2 API. Dedicated feature/worker gates default OFF; no payment routes."""

import json
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_identity import _error, _identity, _media_path, authenticated_actor
from core.config import settings
from db.canonical_generation import AdmissionError, _receipt_credits, admit_in, quote_in
from db.canonical_generation_models import (
    CanonicalAdmission,
    CanonicalQuote,
    CanonicalSubmissionOutbox,
)
from db.canonical_photo_registry import allowed_models
from db.models import Generation, GenerationStatus, GenerationType, User
from db.session import get_session

router = APIRouter(prefix="/internal/v1", include_in_schema=False)


async def _owned(session, subject, receipt_id):
    identity = await _identity(session, subject)
    user = await session.get(User, identity.user_id) if identity else None
    if not user or user.is_banned:
        raise _error(404, "not_found")
    row = (
        await session.execute(
            select(CanonicalAdmission, CanonicalSubmissionOutbox, Generation)
            .join(CanonicalQuote, CanonicalQuote.id == CanonicalAdmission.quote_id)
            .join(
                CanonicalSubmissionOutbox,
                CanonicalSubmissionOutbox.admission_id == CanonicalAdmission.id,
            )
            .join(Generation, Generation.id == CanonicalAdmission.generation_id)
            .where(
                CanonicalAdmission.id == receipt_id,
                CanonicalAdmission.user_id == user.id,
                CanonicalQuote.identity_id == identity.id,
                Generation.user_id == user.id,
            )
        )
    ).one_or_none()
    if not row:
        raise _error(404, "not_found")
    return row


class QuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Literal["nano-banana-2", "nano-banana-2.1", "nano-banana-3", "nano-banana-pro", "muse-image-2"]
    prompt: str
    quality: Literal["1K"]
    aspect_ratio: Literal["1:1"]
    count: Literal[1]


class GPTQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Literal["gpt-image-2-text-to-image", "gpt-image-2.5-sunburst"]
    prompt: str
    quality: Literal["2K"]
    aspect_ratio: Literal["1:1"]
    count: Literal[1]


class SeedreamQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Literal["seedream/5-pro-text-to-image"]
    prompt: str
    quality: Literal["basic"]
    aspect_ratio: Literal["1:1"]
    count: Literal[1]


class VideoQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Literal["happywan", "bytedance/seedance-2-5"]
    prompt: str
    resolution: Literal["480p"]
    duration: Literal[4]
    aspect_ratio: Literal["9:16"]
    generate_audio: Literal[False]
    count: Literal[1]


class AdmitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    quote_id: str
    request_key: str


def _parse(request, schema):
    def pairs(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("Duplicate field")
        return values

    try:
        data = json.loads(request.state.canonical_body, object_pairs_hook=pairs)
        if schema is QuoteInput and (
            not isinstance(data, dict) or type(data.get("count")) is not int
        ):
            raise ValueError("Invalid count")
        if schema is QuoteInput and data.get("model") in ("gpt-image-2-text-to-image", "gpt-image-2.5-sunburst"):
            schema = GPTQuoteInput
        if schema is QuoteInput and data.get("model") == "seedream/5-pro-text-to-image":
            schema = SeedreamQuoteInput
        if schema is QuoteInput and data.get("model") in ("happywan", "bytedance/seedance-2-5"):
            if type(data.get("duration")) is not int or type(data.get("generate_audio")) is not bool:
                raise ValueError("Invalid video controls")
            schema = VideoQuoteInput
        return schema.model_validate(data)
    except (ValueError, ValidationError, AttributeError):
        raise _error(422, "invalid_body") from None


def _write_gate():
    if not (
        settings.APIX_INTERNAL_LINK_ENABLED
        and settings.APIX_CANONICAL_GENERATION_ENABLED
        and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
    ):
        raise _error(503, "canonical_admission_unavailable")


def _admission_error(exc):
    message = str(exc)
    if message == "Insufficient funds":
        return _error(402, "insufficient_funds")
    if message in (
        "Quote unavailable",
        "MAX account must be linked",
        "Canonical account unavailable",
    ):
        return _error(404, "not_found")
    if message in (
        "Quote expired",
        "Tariff changed; requote",
        "Idempotency key conflicts",
        "Quote already admitted",
    ):
        return _error(409, "quote_or_request_conflict")
    return _error(422, "canonical_request_rejected")


@router.post("/generations/quote", status_code=201)
async def quote(
    request: Request,
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _write_gate()
    body = _parse(request, QuoteInput)
    if body.model not in allowed_models(principal[0]):
        raise _error(503, "canonical_admission_unavailable")
    try:
        async with session.begin():
            row = await quote_in(
                session, subject=principal[0], prompt=body.prompt, model=body.model, enabled=True
            )
            result = {
                "quote_id": row.id,
                "model": body.model,
                "credits": _receipt_credits(row.credits, body.model),
                "expires_at": row.expires_at.isoformat(),
            }
        return result
    except AdmissionError as exc:
        raise _admission_error(exc) from None
    except ValueError:
        raise _error(422, "canonical_request_rejected") from None


@router.post("/generations/admit", status_code=202)
async def admit(
    request: Request,
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _write_gate()
    body = _parse(request, AdmitInput)
    try:
        async with session.begin():
            row = await admit_in(
                session,
                subject=principal[0],
                quote_id=body.quote_id,
                request_key=body.request_key,
                permitted_models=allowed_models(principal[0]),
                enabled=True,
            )
            receipt_id = row.id
        receipt, out, gen = await _owned(session, principal[0], receipt_id)
        return _job_view(receipt, out, gen)
    except AdmissionError as exc:
        raise _admission_error(exc) from None


@router.get("/generations/by-request/{request_key}")
async def by_request(
    request_key: str,
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    identity = await _identity(session, principal[0])
    if not identity:
        raise _error(404, "not_found")
    receipt_id = await session.scalar(
        select(CanonicalAdmission.id).where(
            CanonicalAdmission.user_id == identity.user_id,
            CanonicalAdmission.request_key == request_key,
        )
    )
    if not receipt_id:
        raise _error(404, "not_found")
    return _job_view(*(await _owned(session, principal[0], receipt_id)))


@router.get("/generations/{receipt_id}")
async def status(
    receipt_id: str,
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    return _job_view(*(await _owned(session, principal[0], receipt_id)))


def _job_view(receipt, out, gen):
    state = "done" if out.state == "done" else "failed" if out.state == "failed" else "processing"
    media = (
        f"/internal/v1/generations/{receipt.id}/media"
        if state == "done" and gen.status == GenerationStatus.done
        else None
    )
    return {
        "job_id": receipt.id,
        "work_id": str(gen.id) if state == "done" and gen.status == GenerationStatus.done else None,
        "status": state,
        "model": gen.model,
        "credits": _receipt_credits(receipt.credits, gen.model),
        **({"actual_credits": _receipt_credits(Decimal(str(gen.credits_spent)) if state == "done" else Decimal(0), gen.model) if state in ("done", "failed") else None} if gen.gen_type == GenerationType.video else {}),
        "media_path": media,
        "recovery_required": out.state == "unknown",
    }


@router.get("/generations/{receipt_id}/media")
async def media(
    receipt_id: str,
    principal=Depends(authenticated_actor),
    session: AsyncSession = Depends(get_session),
):
    _, out, gen = await _owned(session, principal[0], receipt_id)
    if (
        out.state != "done"
        or gen.status != GenerationStatus.done
        or gen.gen_type not in (GenerationType.image, GenerationType.video)
    ):
        raise _error(404, "not_found")
    local = _media_path(gen.result_url, gen.gen_type.value)
    if not local:
        raise _error(404, "not_found")
    path, mime = local
    return FileResponse(
        path,
        media_type=mime,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
