"""One-shot canonical NB2 worker port; deliberately unscheduled/default off."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from sqlalchemy import select, update

from api import neironych_image_adapter as transport
from api import neironych_nano2 as nb2
from api.public_files import local_upload_path_from_url
from db.canonical_generation import AdmissionError, _hash, settle_feed_payout_in
from db.canonical_generation_models import CanonicalAdmission, CanonicalSubmissionOutbox
from db.models import CreditLedgerEntry, Generation, GenerationStatus, ImageSession, User


@dataclass(frozen=True)
class Outcome:
    status: str
    durable_url: str | None = None


@dataclass(frozen=True)
class Claim:
    admission_id: str
    request_id: str
    payload: dict
    snapshot: dict


class Provider(Protocol):
    def prepare(self, payload: dict, request_id: str) -> dict: ...
    async def submit(self, claim: Claim) -> Outcome: ...
    async def observe(self, claim: Claim) -> Outcome: ...


class NeironychNB2:
    """Existing adapter, explicitly no Nexus/KIE fallback."""

    def prepare(self, payload, request_id):
        return nb2.snapshot(payload, request_id)

    @staticmethod
    def _durable(url):
        path = local_upload_path_from_url(url)
        if path is None or not path.is_file():
            raise AdmissionError("Canonical result not durably stored")
        return url

    async def submit(self, claim):
        async def verify_snapshot(request_id, snapshot):
            if request_id != claim.request_id or any(
                snapshot[k] != claim.snapshot.get(k)
                for k in (
                    "version",
                    "request_id",
                    "model_key",
                    "endpoint",
                    "body_json",
                    "body_sha256",
                    "credential_scope",
                )
            ):
                raise AdmissionError("Provider snapshot changed")

        try:
            url = await nb2.generate(
                prompt=claim.payload["prompt"],
                image_urls=[],
                aspect_ratio="1:1",
                quality="1K",
                request_id=claim.request_id,
                before_submit=verify_snapshot,
            )
            return Outcome("done", self._durable(url))
        except transport.NeironychImageRejected:
            return Outcome("failed")

    async def observe(self, claim):
        expected = nb2.snapshot(claim.payload, claim.request_id)
        if any(
            expected[k] != claim.snapshot.get(k)
            for k in (
                "version",
                "request_id",
                "model_key",
                "endpoint",
                "body_json",
                "body_sha256",
            )
        ) or not hmac.compare_digest(
            str(claim.snapshot.get("credential_scope", "")), expected["credential_scope"]
        ):
            return Outcome("unknown")
        state = await transport.fetch_nano_banana21_status(
            claim.request_id, expected_model=nb2.MODEL
        )
        if state["status"] in {"failed", "cancelled", "timeout"}:
            return Outcome("failed")
        if state["status"] != "completed":
            return Outcome("unknown")
        if state.get("result_url"):
            url = await transport.mirror_verified_nano_banana21_result(state["result_url"])
        else:
            # Exact cached-response recovery only after authenticated completed
            # receipt, never when submission acceptance remains ambiguous.
            url = await nb2.recover_completed(claim.snapshot, claim.request_id)
        return Outcome("done", self._durable(url))


async def _claim(factory, provider, *, reconcile=False):
    async with factory.begin() as s:
        states = ("submitting", "unknown", "accepted") if reconcile else ("held",)
        now = datetime.now(timezone.utc)
        query = select(CanonicalSubmissionOutbox).where(CanonicalSubmissionOutbox.state.in_(states))
        if reconcile:
            query = query.where(CanonicalSubmissionOutbox.next_reconcile_at <= now).order_by(
                CanonicalSubmissionOutbox.next_reconcile_at, CanonicalSubmissionOutbox.admission_id
            )
        else:
            query = query.order_by(
                CanonicalSubmissionOutbox.created_at, CanonicalSubmissionOutbox.admission_id
            )
        out = await s.scalar(query.limit(1).with_for_update(skip_locked=True))
        if not out:
            return None
        row = await s.get(CanonicalAdmission, out.admission_id)
        gen = await s.get(Generation, row.generation_id, with_for_update=True)
        if (
            gen.status not in (GenerationStatus.pending, GenerationStatus.processing)
            or gen.task_id != "web:canonical-held:" + row.provider_request_id
        ):
            raise AdmissionError("Canonical job ownership lost")
        if _hash(out.payload) != out.payload_hash:
            raise AdmissionError("Outbox payload changed")
        payload = out.payload["payload"]
        if not reconcile:
            out.provider_snapshot = provider.prepare(payload, row.provider_request_id)
            out.state = "submitting"
            gen.status = GenerationStatus.processing
        out.next_reconcile_at = now + timedelta(seconds=30)
        if not out.provider_snapshot:
            raise AdmissionError("Missing canonical receipt snapshot")
        return Claim(row.id, row.provider_request_id, payload, out.provider_snapshot)


async def _settle(factory, claim, outcome):
    async with factory.begin() as s:
        out = await s.get(CanonicalSubmissionOutbox, claim.admission_id, with_for_update=True)
        row = await s.get(CanonicalAdmission, claim.admission_id)
        gen = await s.get(Generation, row.generation_id, with_for_update=True)
        if out.state in ("done", "failed"):
            return out.state
        if (
            out.state not in ("submitting", "unknown", "accepted")
            or row.provider_request_id != claim.request_id
        ):
            raise AdmissionError("Canonical receipt changed")
        if gen.status not in (GenerationStatus.pending, GenerationStatus.processing):
            raise AdmissionError("Canonical generation already externally finalized")
        if outcome.status == "done" and outcome.durable_url:
            gen.status = GenerationStatus.done
            gen.result_url = outcome.durable_url
            import json

            gen.result_urls = json.dumps([outcome.durable_url])
            gen.finished_at = datetime.now(timezone.utc)
            image = await s.get(ImageSession, gen.image_session_id, with_for_update=True)
            image.last_result_url = outcome.durable_url
            image.last_generation_id = gen.id
            out.state = "done"
            await s.flush()
            await settle_feed_payout_in(s, generation_id=gen.id)
        elif outcome.status == "failed":
            credits = float(row.credits)
            balance = await s.scalar(
                update(User)
                .where(User.id == row.user_id)
                .values(credits=User.credits + credits)
                .returning(User.credits)
            )
            if balance is None:
                raise AdmissionError("Canonical wallet missing")
            gen.status = GenerationStatus.failed
            gen.error_msg = "Generation rejected or definitively failed"
            gen.finished_at = datetime.now(timezone.utc)
            out.state = "failed"
            s.add(
                CreditLedgerEntry(
                    user_id=row.user_id,
                    delta=credits,
                    balance_after=float(balance),
                    entry_type="generation_refund",
                    source_type="generation",
                    source_id=str(gen.id),
                )
            )
        else:
            out.state = "unknown"
        await s.flush()
        return out.state


async def run_once(factory, provider: Provider, *, enabled=False, reconcile=False):
    if not enabled:
        return "disabled"
    claim = await _claim(factory, provider, reconcile=reconcile)
    if claim is None:
        return "idle"
    try:
        # The durable claim transaction has ended before external I/O.
        outcome = await (provider.observe(claim) if reconcile else provider.submit(claim))
    except Exception:
        outcome = Outcome("unknown")
    return await _settle(factory, claim, outcome)


async def run_scheduler(stop):
    """Only invoked by lifespan when all independent canonical gates are on."""
    import asyncio
    import logging

    from core.config import settings
    from db.session import AsyncSessionLocal

    log = logging.getLogger(__name__)
    provider = NeironychNB2()
    while not stop.is_set():
        if not (
            settings.APIX_INTERNAL_LINK_ENABLED
            and settings.APIX_CANONICAL_GENERATION_ENABLED
            and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        ):
            break
        for reconcile in (False, True):
            if stop.is_set():
                break
            try:
                await run_once(AsyncSessionLocal, provider, enabled=True, reconcile=reconcile)
            except Exception:
                log.exception("Canonical NB2 worker deferred")
        try:
            await asyncio.wait_for(stop.wait(), timeout=10)
        except TimeoutError:
            pass
