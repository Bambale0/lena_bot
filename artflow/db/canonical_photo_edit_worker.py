"""One-shot private edit worker port, unscheduled and fake-only runtime."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from sqlalchemy import select

from core.canonical_media_storage import MediaError
from core.canonical_private_edit import MODEL, exact_multipart_snapshot
from db.canonical_generation import AdmissionError, _hash
from db.canonical_generation_models import (
    CanonicalAdmission,
    CanonicalQuote,
    CanonicalSubmissionOutbox,
)
from db.canonical_generation_worker import Claim, Outcome, _settle, fail_generation_in
from db.canonical_photo_edit import EditStorage, validate_edit_quote
from db.models import Generation, GenerationStatus, PlatformIdentity


class EditProvider(Protocol):
    async def submit(self, claim: Claim, files: list) -> Outcome: ...
    async def observe(self, claim: Claim) -> Outcome: ...


@dataclass(frozen=True)
class EditRuntime:
    storage: EditStorage
    provider: EditProvider


async def _claim_edit(factory, runtime, *, reconcile=False):
    async with factory.begin() as s:
        states = ("submitting", "unknown", "accepted") if reconcile else ("held",)
        query = select(CanonicalSubmissionOutbox).where(
            CanonicalSubmissionOutbox.state.in_(states),
            CanonicalSubmissionOutbox.payload["private_edit"].as_string().is_not(None),
        )
        now = datetime.now(timezone.utc)
        if reconcile:
            query = query.where(CanonicalSubmissionOutbox.next_reconcile_at <= now).order_by(CanonicalSubmissionOutbox.next_reconcile_at)
        else:
            query = query.order_by(CanonicalSubmissionOutbox.created_at)
        out = await s.scalar(query.limit(1).with_for_update(skip_locked=True))
        if not out:
            return None
        row = await s.get(CanonicalAdmission, out.admission_id)
        gen = await s.get(Generation, row.generation_id, with_for_update=True)
        quote = await s.get(CanonicalQuote, row.quote_id)
        if (gen.model != MODEL or gen.task_id != "web:canonical-held:"+row.provider_request_id
                or gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
                or quote.payload_hash != _hash(quote.payload) or out.payload != quote.payload
                or out.payload_hash != quote.payload_hash):
            raise AdmissionError("Private edit receipt changed")
        snapshot = exact_multipart_snapshot(out.payload["payload"], out.payload["refs"], row.provider_request_id)
        if not reconcile:
            # Fresh ownership/identity and exact private bytes must still hold.
            try:
                subject = out.payload["private_edit"]["subject"]
                identity = await s.get(PlatformIdentity, quote.identity_id)
                if not identity or identity.subject != subject or identity.user_id != row.user_id:
                    raise AdmissionError("Private references unavailable")
                await validate_edit_quote(s, runtime.storage, quote, subject=subject, user_id=row.user_id)
            except AdmissionError:
                # Definitive failure before any provider submit; release hold.
                await fail_generation_in(s, row, gen, out)
                await s.flush()
                return "failed"
            out.provider_snapshot = snapshot
            out.state = "submitting"
            gen.status = GenerationStatus.processing
        elif out.provider_snapshot != snapshot:
            raise AdmissionError("Private edit provider snapshot changed")
        out.next_reconcile_at = now + timedelta(seconds=30)
        return Claim(row.id, row.provider_request_id, out.payload["payload"], snapshot), row.user_id


async def run_edit_once(factory, runtime: EditRuntime | None, *, enabled=False, reconcile=False):
    if not enabled or runtime is None:
        return "disabled"
    claimed = await _claim_edit(factory, runtime, reconcile=reconcile)
    if claimed is None:
        return "idle"
    if claimed == "failed":
        return claimed
    claim, owner_id = claimed
    if reconcile:
        # Never redispatch an edit. Missing or unknown receipt stays unknown.
        try:
            outcome = await runtime.provider.observe(claim)
        except Exception:
            outcome = Outcome("unknown")
    else:
        with ExitStack() as stack:
            files = []
            try:
                for ref in claim.snapshot["refs"]:
                    file = await asyncio.to_thread(runtime.storage.media_runtime.storage.open_verified,
                                                   owner_id, ref["sha256"], ref["size_bytes"])
                    stack.enter_context(file)
                    files.append((ref["field"], (ref["filename"], file, ref["mime"])))
            except MediaError:
                # File gone before provider submit; definite no-charge failure.
                return await _settle(factory, claim, Outcome("failed"))
            try:
                outcome = await runtime.provider.submit(claim, files)
            except Exception:
                outcome = Outcome("unknown")
    return await _settle(factory, claim, outcome)
