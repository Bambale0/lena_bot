"""Dedicated fake generation port. No schedule or real provider configuration."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from sqlalchemy import select

from db.canonical_generation import AdmissionError, _hash
from db.canonical_generation_models import (
    CanonicalAdmission,
    CanonicalQuote,
    CanonicalSubmissionOutbox,
)
from db.canonical_generation_worker import Claim, Outcome, _settle, fail_generation_in
from db.canonical_video_ref import (
    MARKER,
    MODELS,
    VideoRefStorage,
    may_start,
    now,
    validate_ref_quote,
)
from db.models import Generation, GenerationStatus


class VideoRefProvider(Protocol):
    async def submit(self, claim: Claim) -> Outcome: ...
    async def observe(self, claim: Claim) -> Outcome: ...


@dataclass(frozen=True)
class VideoRefRuntime:
    storage: VideoRefStorage
    provider: VideoRefProvider | None

    def __post_init__(self):
        if self.storage.real != (self.provider is None):
            raise ValueError("Real preparation cannot mount a generation provider")


async def _claim(factory, runtime, *, reconcile=False):
    async with factory.begin() as s:
        states = ("submitting", "unknown", "accepted") if reconcile else ("held",)
        query = select(CanonicalSubmissionOutbox).where(
            CanonicalSubmissionOutbox.state.in_(states),
            CanonicalSubmissionOutbox.payload[MARKER].as_string().is_not(None),
        )
        if reconcile:
            query = query.where(CanonicalSubmissionOutbox.next_reconcile_at <= now()).order_by(
                CanonicalSubmissionOutbox.next_reconcile_at
            )
        else:
            query = query.order_by(CanonicalSubmissionOutbox.created_at)
        out = await s.scalar(query.limit(1).with_for_update(skip_locked=True))
        if not out:
            return None
        row = await s.get(CanonicalAdmission, out.admission_id)
        gen = await s.get(Generation, row.generation_id, with_for_update=True)
        quote = await s.get(CanonicalQuote, row.quote_id)
        if (
            gen.model not in MODELS
            or gen.task_id != "web:canonical-held:" + row.provider_request_id
            or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or quote.payload_hash != _hash(quote.payload)
            or out.payload != quote.payload
            or out.payload_hash != quote.payload_hash
            or out.payload["payload"]["model"] != gen.model
        ):
            raise AdmissionError("Video reference receipt changed")
        if not reconcile:
            try:
                subject = out.payload[MARKER]["subject"]
                if not may_start(subject, gen.model):
                    raise AdmissionError("Preparation unavailable")
                _, wire = await validate_ref_quote(
                    s, runtime.storage, quote, subject=subject, user_id=row.user_id, worker=True
                )
            except AdmissionError:
                await fail_generation_in(s, row, gen, out)
                return "failed"
            snapshot = {
                "version": 1,
                "request_id": row.provider_request_id,
                "body": wire,
                "body_sha256": _hash(wire),
                "preparation": out.payload[MARKER],
            }
            out.provider_snapshot = snapshot
            out.state = "submitting"
            gen.status = GenerationStatus.processing
        else:
            snapshot = out.provider_snapshot
            if (
                not snapshot
                or snapshot.get("request_id") != row.provider_request_id
                or snapshot.get("body_sha256") != _hash(snapshot["body"])
                or snapshot.get("preparation") != out.payload[MARKER]
            ):
                raise AdmissionError("Video reference snapshot changed")
        out.next_reconcile_at = now() + timedelta(seconds=30)
        return Claim(row.id, row.provider_request_id, out.payload["payload"], snapshot)


async def run_video_ref_once(factory, runtime, *, enabled=False, reconcile=False):
    if not enabled or runtime is None or runtime.storage.real or runtime.provider is None:
        return "disabled"
    claim = await _claim(factory, runtime, reconcile=reconcile)
    if claim is None:
        return "idle"
    if claim == "failed":
        return claim
    try:
        outcome = await (
            runtime.provider.observe(claim) if reconcile else runtime.provider.submit(claim)
        )
    except Exception:
        outcome = Outcome("unknown")
    return await _settle(factory, claim, outcome)
