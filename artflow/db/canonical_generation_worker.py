"""One-shot canonical NB2 worker port; deliberately unscheduled/default off."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

from sqlalchemy import select

from api import neironych_image_adapter as transport
from api import neironych_nano2 as nb2
from api import neironych_nano3 as nb3
from api import neironych_nano_pro_runtime as pro
from api.public_files import local_upload_path_from_url
from core import canonical_gpt_storage as gpt_storage
from core.canonical_gpt_storage import valid_candidate as valid_gpt_candidate
from core.config import settings
from core.happywan_billing import HappyWanReserve, settle_reserve
from core.neironych_nano3_contract import MULTI_IMAGE_MODELS, MUSE_MODEL
from db import canonical_gpt_adapter as gpt
from db import canonical_seedream5_adapter as seedream5
from db.canonical_generation import AdmissionError, _hash, adjust_balance_in, settle_feed_payout_in
from db.canonical_generation_models import CanonicalAdmission, CanonicalSubmissionOutbox
from db.canonical_photo_registry import CONTRACTS
from db.canonical_video_adapter import SEEDANCE_MODEL, VIDEO_ADAPTERS
from db.models import (
    CreditLedgerEntry,
    Generation,
    GenerationStatus,
    GenerationType,
    ImageSession,
    User,
)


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


class NeironychPhotos:
    """Reviewed direct adapters only. NB2.1 has read-only durable receipt
    recovery, never a cached-response POST replay."""

    def prepare(self, payload, request_id):
        model = payload.get("model")
        if model in VIDEO_ADAPTERS:
            return VIDEO_ADAPTERS[model]().prepare(payload, request_id)
        if model == seedream5.MODEL:
            return seedream5.prepare(payload, request_id)
        if model in gpt.MODELS:
            return gpt.prepare(payload, request_id)
        contract = CONTRACTS.get(model)
        if contract is None or payload != contract.payload(payload.get("prompt")):
            raise AdmissionError("Unknown or changed canonical photo payload")
        if model == nb2.MODEL:
            return nb2.snapshot(payload, request_id)
        if model in MULTI_IMAGE_MODELS:
            return nb3.snapshot(payload, request_id)
        if model == pro.MODEL:
            return pro.snapshot(payload, request_id, model_key=model)
        if model != transport.MODEL_NAME:
            raise AdmissionError("Unsupported direct photo adapter")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        scope = hashlib.sha256(
            (transport._https_base_url() + "\0" + settings.NEIRONYCH_API_KEY).encode()
        ).hexdigest()
        return {
            "version": 1,
            "request_id": request_id,
            "model_key": model,
            "endpoint": "generations",
            "body_json": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "credential_scope": scope,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }

    @staticmethod
    def _durable(url):
        path = local_upload_path_from_url(url)
        if path is None or not path.is_file():
            raise AdmissionError("Canonical result not durably stored")
        return url

    @staticmethod
    def _matches(expected, saved):
        return all(
            expected[k] == saved.get(k)
            for k in (
                "version",
                "request_id",
                "model_key",
                "endpoint",
                "body_json",
                "body_sha256",
            )
        ) and hmac.compare_digest(
            str(saved.get("credential_scope", "")), expected["credential_scope"]
        )

    async def submit(self, claim):
        if claim.payload.get("model") in VIDEO_ADAPTERS:
            return await VIDEO_ADAPTERS[claim.payload["model"]]().submit(claim)
        if claim.payload.get("model") in gpt.MODELS:
            return await gpt.submit(claim)
        if claim.payload.get("model") == seedream5.MODEL:
            try:
                return Outcome("done", self._durable(await seedream5.submit(claim)))
            except transport.NeironychImageRejected:
                return Outcome("failed")
        if not self._matches(self.prepare(claim.payload, claim.request_id), claim.snapshot):
            raise AdmissionError("Provider snapshot changed")

        async def verify_snapshot(request_id, snapshot):
            if request_id != claim.request_id or not self._matches(snapshot, claim.snapshot):
                raise AdmissionError("Provider snapshot changed")

        try:
            if claim.payload["model"] == nb2.MODEL:
                url = await nb2.generate(
                    prompt=claim.payload["prompt"],
                    image_urls=[],
                    aspect_ratio="1:1",
                    quality="1K",
                    request_id=claim.request_id,
                    before_submit=verify_snapshot,
                )
            elif claim.payload["model"] in MULTI_IMAGE_MODELS:
                urls = await nb3.generate(
                    prompt=claim.payload["prompt"],
                    image_urls=[],
                    aspect_ratio="1:1",
                    quality="1K",
                    n=1,
                    request_id=claim.request_id,
                    before_submit=verify_snapshot,
                    model_key=claim.payload["model"],
                )
                if len(urls) != 1:
                    raise AdmissionError("Canonical multi-image result count mismatch")
                url = urls[0]
            elif claim.payload["model"] == pro.MODEL:
                url = await pro.generate(
                    prompt=claim.payload["prompt"],
                    image_urls=[],
                    aspect_ratio="1:1",
                    quality="1K",
                    request_id=claim.request_id,
                    before_submit=verify_snapshot,
                    model_key=pro.MODEL,
                )
            elif claim.payload["model"] == transport.MODEL_NAME:
                # The exact request was persisted by the committed claim;
                # legacy NB2.1 direct adapter has no before_submit hook.
                url = await transport.generate_nano_banana21_image(
                    prompt=claim.payload["prompt"],
                    image_urls=[],
                    aspect_ratio="1:1",
                    quality="1K",
                    request_id=claim.request_id,
                )
            else:
                raise AdmissionError("Unsupported direct photo adapter")
            return Outcome("done", self._durable(url))
        except transport.NeironychImageRejected:
            return Outcome("failed")

    async def observe(self, claim):
        if claim.payload.get("model") in VIDEO_ADAPTERS:
            return await VIDEO_ADAPTERS[claim.payload["model"]]().observe(claim)
        if claim.payload.get("model") in gpt.MODELS:
            return await gpt.observe(claim)
        if claim.payload.get("model") == seedream5.MODEL:
            state, url = await seedream5.observe(claim)
            return Outcome(state, self._durable(url) if url else None)
        if not self._matches(self.prepare(claim.payload, claim.request_id), claim.snapshot):
            return Outcome("unknown")
        model = claim.payload["model"]
        strict = {"require_exact_receipt": True} if model in (MULTI_IMAGE_MODELS | {pro.MODEL}) else {}
        state = await transport.fetch_nano_banana21_status(
            claim.request_id, expected_model=model, **strict
        )
        if state["status"] in {"failed", "cancelled"} or (state["status"] == "timeout" and model != MUSE_MODEL):
            return Outcome("failed")
        if state["status"] != "completed":
            return Outcome("unknown")
        if state.get("result_url"):
            url = await transport.mirror_verified_nano_banana21_result(state["result_url"])
        elif model == nb2.MODEL:
            # Existing NB2 explicit cached-response recovery only after
            # authenticated completed receipt.
            url = await nb2.recover_completed(claim.snapshot, claim.request_id)
        elif model in MULTI_IMAGE_MODELS:
            urls = await nb3.recover_completed(claim.snapshot, claim.request_id, model_key=model)
            if len(urls) != 1:
                return Outcome("unknown")
            url = urls[0]
        elif model == pro.MODEL:
            url = await pro.recover_completed(claim.snapshot, claim.request_id, model_key=model)
        else:
            # NB2.1's verified supplier receipt exposes durable media by GET.
            # Missing media is not permission to re-POST.
            return Outcome("unknown")
        return Outcome("done", self._durable(url))


# Preserve the existing internal one-shot test/import seam.
NeironychNB2 = NeironychPhotos


async def _claim(factory, provider, *, reconcile=False):
    async with factory.begin() as s:
        states = ("submitting", "unknown", "accepted") if reconcile else ("held",)
        now = datetime.now(timezone.utc)
        # Private edit has its own explicitly injected worker. Generic text/
        # video scheduler must never submit a private edit as text-only.
        query = select(CanonicalSubmissionOutbox).where(
            CanonicalSubmissionOutbox.state.in_(states),
            CanonicalSubmissionOutbox.payload["private_edit"].as_string().is_(None),
            CanonicalSubmissionOutbox.payload["private_video_ref"].as_string().is_(None),
        )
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
        if _hash(out.payload) != out.payload_hash or "private_edit" in out.payload or "private_video_ref" in out.payload:
            raise AdmissionError("Outbox payload changed")
        payload = out.payload["payload"]
        if payload.get("model") != gen.model:
            raise AdmissionError("Canonical generation model mismatch")
        if not reconcile:
            out.provider_snapshot = provider.prepare(payload, row.provider_request_id)
            out.state = "submitting"
            gen.status = GenerationStatus.processing
        out.next_reconcile_at = now + timedelta(seconds=30)
        if not out.provider_snapshot:
            raise AdmissionError("Missing canonical receipt snapshot")
        return Claim(row.id, row.provider_request_id, payload, out.provider_snapshot)


async def fail_generation_in(s, row, gen, out):
    """Locked terminal transaction, exactly one refund for an accepted hold."""
    credits = row.credits
    balance = await adjust_balance_in(s, user_id=row.user_id, column=User.credits, delta=credits)
    gen.status = GenerationStatus.failed
    gen.error_msg = "Generation rejected or definitively failed"
    gen.finished_at = datetime.now(timezone.utc)
    out.state = "failed"
    s.add(CreditLedgerEntry(user_id=row.user_id, delta=float(credits), balance_after=float(balance),
                            entry_type="generation_refund", source_type="generation", source_id=str(gen.id)))


async def _settle(factory, claim, outcome, *, private_edit_promote=None):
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
        if private_edit_promote is not None:
            if out.payload.get("private_edit") is None:
                raise AdmissionError("Missing private edit contract")
            snapshot = dict(out.provider_snapshot)
            initial = {key: value for key, value in snapshot.items() if key != "provider_generation_id"}
            submitted = {key: value for key, value in claim.snapshot.items() if key != "provider_generation_id"}
            if initial != submitted:
                raise AdmissionError("Private edit receipt snapshot changed")
            observed_id = getattr(outcome, "provider_generation_id", None)
            if observed_id:
                if snapshot.get("provider_generation_id") and snapshot["provider_generation_id"] != observed_id:
                    out.state = "unknown"
                    return out.state
                snapshot["provider_generation_id"] = observed_id
                out.provider_snapshot = snapshot
            if outcome.status in ("done", "failed"):
                proof = getattr(outcome, "proof", None)
                if (not observed_id or not isinstance(proof, dict)
                        or proof.get("generation_id") != observed_id
                        or proof.get("request_fingerprint") != snapshot["request_hash"]
                        or proof.get("status") != ("completed" if outcome.status == "done" else "failed")):
                    out.state = "unknown"
                    return out.state
                if outcome.status == "done":
                    try:
                        result_url = private_edit_promote(claim, outcome)
                    except (ValueError, OSError, TypeError, KeyError):
                        out.state = "unknown"
                        return out.state
                    outcome = Outcome("done", result_url)
                snapshot["receipt_proof"] = proof
                out.provider_snapshot = snapshot
        if gen.gen_type == GenerationType.video:
            observed_id = getattr(outcome, "provider_id", None)
            if observed_id:
                saved_id = out.provider_snapshot.get("provider_id")
                if saved_id and saved_id != observed_id:
                    out.state = "unknown"
                    return out.state
                out.provider_snapshot = {**out.provider_snapshot, "provider_id": observed_id}
        if gen.model in gpt.MODELS:
            snapshot = dict(out.provider_snapshot)
            observed_id = getattr(outcome, "provider_id", None)
            if observed_id:
                if snapshot.get("provider_id") and snapshot["provider_id"] != observed_id:
                    out.state = "unknown"
                    return out.state
                snapshot["provider_id"] = observed_id
            candidate = getattr(outcome, "candidate", None)
            if candidate:
                if snapshot.get("candidate") and snapshot["candidate"] != candidate:
                    out.state = "unknown"
                    return out.state
                snapshot["candidate"] = candidate
            out.provider_snapshot = snapshot
            if outcome.status == "failed" and snapshot.get("candidate"):
                out.state = "unknown"
                return out.state
            if outcome.status == "done":
                proof = getattr(outcome, "charge_receipt", None)
                if not gpt.valid_proof(proof) or not valid_gpt_candidate(candidate) or not observed_id:
                    out.state = "unknown"
                    return out.state
                # Provider I/O is over. Only this locked terminal owner may
                # atomically promote the private verified original. A local
                # storage failure holds the job with its immutable candidate.
                try:
                    result_url = gpt_storage.promote(snapshot["candidate_slot"], candidate)
                except (ValueError, OSError):
                    out.state = "unknown"
                    return out.state
                snapshot["charge_receipt"] = proof
                out.provider_snapshot = dict(snapshot)
                outcome = Outcome("done", result_url)
        if outcome.status == "done" and outcome.durable_url:
            gen.status = GenerationStatus.done
            gen.result_url = outcome.durable_url
            gen.result_urls = json.dumps([outcome.durable_url])
            gen.finished_at = datetime.now(timezone.utc)
            if gen.model == SEEDANCE_MODEL:
                bill = out.payload.get("billing")
                params = json.loads(gen.input_params)
                if (not isinstance(bill, dict) or bill != params.get("canonical_seedance_billing")
                        or bill.get("settled") is not False or bill.get("policy") != "fixed-output-v1"
                        or Decimal(bill["reserved_credits"]) != row.credits
                        or Decimal(bill["rate"]) * 4 != row.credits
                        or Decimal(str(gen.credits_spent)) != row.credits
                        or type(outcome.billed_seconds) is not int or outcome.billed_seconds != 4):
                    raise AdmissionError("Seedance billing snapshot or usage invalid")
                params["canonical_seedance_billing"] = {**bill, "settled": True, "actual_billed_seconds": "4", "final_credits": format(row.credits, ".6f"), "refunded_credits": "0.000000"}
                gen.input_params = json.dumps(params)
            elif gen.gen_type == GenerationType.video:
                bill = out.payload.get("billing")
                params = json.loads(gen.input_params)
                if bill != params.get("happywan_billing") or bill.get("settled") is not False:
                    raise AdmissionError("Video billing snapshot changed")
                reserve = HappyWanReserve(Decimal(bill["rate"]), Decimal(bill["reserved_seconds"]), Decimal(bill["reserved_credits"]))
                if reserve.credits != row.credits or reserve.credits != Decimal(str(gen.credits_spent)):
                    raise AdmissionError("Video reserve does not match admission")
                final = settle_reserve(reserve, provider_billed_seconds=outcome.billed_seconds)
                if any(Decimal(str(float(value))) != value for value in (final.final_credits, final.refund_credits)):
                    raise AdmissionError("Video settlement precision unavailable")
                if final.refund_credits:
                    balance = await adjust_balance_in(s, user_id=row.user_id, column=User.credits, delta=final.refund_credits)
                    s.add(CreditLedgerEntry(user_id=row.user_id, delta=float(final.refund_credits), balance_after=float(balance), entry_type="happywan_duration_refund", source_type="generation", source_id=str(gen.id)))
                gen.credits_spent = float(final.final_credits)
                params["happywan_billing"] = {**bill, "settled": True, "actual_billed_seconds": str(final.billed_seconds), "final_credits": str(final.final_credits), "refunded_credits": str(final.refund_credits)}
                gen.input_params = json.dumps(params)
            else:
                image = await s.get(ImageSession, gen.image_session_id, with_for_update=True)
                image.last_result_url = outcome.durable_url
                image.last_generation_id = gen.id
            out.state = "done"
            await s.flush()
            await settle_feed_payout_in(s, generation_id=gen.id)
        elif outcome.status == "failed":
            await fail_generation_in(s, row, gen, out)
        elif outcome.status == "accepted":
            out.state = "accepted"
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

    from db.session import AsyncSessionLocal

    log = logging.getLogger(__name__)
    provider = NeironychPhotos()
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
