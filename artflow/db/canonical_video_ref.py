"""One owned image preparation. Paid quote/admit remain synthetic only."""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from sqlalchemy import or_, select

from api.happywan_contract import build_happywan_payload
from core.config import settings
from core.neironych_seedance_contract import build_seedance_payload
from core.neironych_video_ref_prepare import NeironychImagePreparation, PreparationRejected
from db.canonical_generation import (
    QUOTE_TTL,
    AdmissionError,
    _gate,
    _hash,
    _linked_owner,
    _price,
    _video_billing,
)
from db.canonical_generation_models import CanonicalQuote
from db.canonical_photo_edit import EditStorage, verify_refs_in
from db.canonical_photo_registry import CONTRACTS, allowed_models
from db.canonical_video_adapter import SEEDANCE_MODEL, SEEDANCE_PROVIDER_MODEL
from db.canonical_video_ref_models import VideoRefPreparation

MODELS = frozenset({"happywan", SEEDANCE_MODEL})
REVISION = "canonical-video-one-image-480p-4s-9to16-silent-v1"
MARKER = "private_video_ref"
ACTIVE_MINIMUM = timedelta(minutes=125)
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}")
LABEL = re.compile(r"(?<![\w@])@Image 1(?!\w)")
ANY_REFERENCE = re.compile(r"(?i)(?:@(?:image|video|audio)\b|(?:image|video|audio)\s*\d)")


class PreparationAdapter(Protocol):
    """Prepare once, observe receipt only after ambiguity."""

    async def prepare(self, preparation_id: str, descriptor: dict, model: str, file): ...
    async def observe(self, preparation_id: str, descriptor: dict, model: str): ...


@dataclass(frozen=True)
class VideoRefStorage:
    storage: EditStorage
    adapter: PreparationAdapter
    ttl: timedelta

    def __post_init__(self):
        if self.ttl < ACTIVE_MINIMUM + QUOTE_TTL or self.ttl > timedelta(hours=24):
            raise ValueError("Invalid preparation TTL")
        if self.real:
            from api.public_files import UPLOAD_ROOT

            root = self.adapter.vault.root.resolve()
            for other in (UPLOAD_ROOT.resolve(), self.storage.media_runtime.storage.root.resolve()):
                if root.is_relative_to(other) or other.is_relative_to(root):
                    raise ValueError("Dedicated private read ticket root required")

    @property
    def real(self):
        return isinstance(self.adapter, NeironychImagePreparation)

    @property
    def scope(self):
        return self.adapter.scope if self.real else "fake-v1"


SCOPE_FIELD = "_preparation_scope"
OWNER_FIELD = "_owner_binding"


def row_scope(row):
    return row.descriptor.get(SCOPE_FIELD, "fake-v1")


def media_descriptor(row):
    return {k: v for k, v in row.descriptor.items() if k not in {SCOPE_FIELD, OWNER_FIELD}}


def adapter_descriptor(row):
    descriptor = media_descriptor(row)
    if row_scope(row) != "fake-v1":
        binding = _hash(
            {"identity_id": row.identity_id, "user_id": row.user_id, "media_id": row.media_id}
        )
        if row.descriptor.get(OWNER_FIELD) != binding:
            raise AdmissionError("Preparation unavailable")
        descriptor["owner_binding"] = binding
    return descriptor


def require_scope(runtime, row):
    if row_scope(row) != runtime.scope:
        raise AdmissionError("Preparation unavailable")


def real_scope_allowed(runtime, subject):
    if not runtime.real:
        return True
    adapter = runtime.adapter
    return (
        settings.APIX_CANONICAL_VIDEO_REF_REAL_PREP_ENABLED
        and subject in settings.APIX_CANONICAL_VIDEO_REF_REAL_PREP_MAX_SUBJECTS
        and set(settings.APIX_CANONICAL_VIDEO_REF_STORAGE_HOSTS) == adapter.hosts
        and settings.APIX_CANONICAL_VIDEO_REF_TICKET_DIR == str(adapter.vault.root)
        and settings.APIX_CANONICAL_VIDEO_REF_MAX_BYTES == adapter.max_bytes
        and settings.APIX_CANONICAL_VIDEO_REF_TTL_SECONDS == int(runtime.ttl.total_seconds())
        and adapter.scope
        == adapter.config_scope(
            settings.NEIRONYCH_API_BASE_URL.rstrip("/"),
            settings.NEIRONYCH_API_KEY,
            settings.APIX_CANONICAL_VIDEO_REF_STORAGE_HOSTS,
            settings.APIX_CANONICAL_VIDEO_REF_TICKET_DIR,
            settings.APIX_CANONICAL_VIDEO_REF_MAX_BYTES,
            adapter.vault.identity,
        )
    )


def may_start(subject, model):
    return (
        settings.APIX_INTERNAL_LINK_ENABLED
        and settings.APIX_CANONICAL_VIDEO_REF_ENABLED
        and settings.APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED
        and settings.APIX_CANONICAL_GENERATION_ENABLED
        and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        and settings.APIX_CANONICAL_MEDIA_ENABLED
        and subject in settings.APIX_CANONICAL_GENERATION_MAX_SUBJECTS
        and subject in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
        and subject in settings.APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS
        and model in allowed_models(subject)
    )


def now():
    return datetime.now(timezone.utc)


def fake_proof(
    preparation_id, descriptor, model, expires_at, *, verified_at=None, upload_expires_at=None
):
    """Synthetic evidence format deliberately incapable of a real storage URL."""
    verified_at = verified_at or now()
    upload_expires_at = upload_expires_at or verified_at + timedelta(minutes=15)
    return {
        "preparation_id": preparation_id,
        "media_id": descriptor["media_id"],
        "sha256": descriptor["sha256"],
        "size_bytes": descriptor["size_bytes"],
        "mime": descriptor["mime"],
        "model": model,
        "verified_read_url": "https://canonical-video-ref.fixture.invalid/" + preparation_id,
        "expires_at": expires_at.isoformat(),
        "verified_at": verified_at.isoformat(),
        "upload_expires_at": upload_expires_at.isoformat(),
    }


def checked_proof(row, proof):
    if not isinstance(proof, dict):
        raise AdmissionError("Preparation unavailable")
    try:
        expiry = datetime.fromisoformat(proof["expires_at"])
        if expiry.tzinfo is None or expiry <= now() + ACTIVE_MINIMUM:
            raise ValueError
        verified_at = datetime.fromisoformat(proof["verified_at"])
        upload_expiry = datetime.fromisoformat(proof["upload_expires_at"])
        if (
            verified_at.tzinfo is None
            or upload_expiry.tzinfo is None
            or not row.created_at <= verified_at <= now()
            or not verified_at < upload_expiry <= expiry
        ):
            raise ValueError
        expected = fake_proof(
            row.id,
            row.descriptor,
            row.model,
            expiry,
            verified_at=verified_at,
            upload_expires_at=upload_expiry,
        )
        if proof != expected:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise AdmissionError("Preparation unavailable") from None
    return proof


def verified_proof(runtime, row, proof):
    require_scope(runtime, row)
    if runtime.real:
        try:
            return runtime.adapter.verify_receipt(
                row.id, adapter_descriptor(row), row.model, proof, row.created_at
            )
        except (PreparationRejected, OSError, ValueError):
            raise AdmissionError("Preparation unavailable") from None
    return checked_proof(row, proof)


def view(row, runtime=None):
    state = row.state
    if row.expires_at <= now() + ACTIVE_MINIMUM and state in (
        "pending",
        "preparing",
        "held",
        "prepared",
    ):
        state = "expired"
    if runtime is not None:
        require_scope(runtime, row)
        if runtime.real and state == "prepared":
            try:
                verified_proof(runtime, row, row.proof)
            except AdmissionError:
                row.state = state = "failed"
    return {
        "preparation_id": row.id,
        "model": row.model,
        "media_id": row.media_id,
        "state": state,
        "expires_at": row.expires_at.isoformat(),
        "media_sha256": row.descriptor["sha256"],
        "error_code": "preparation_failed" if state == "failed" else None,
        "recovery_required": state in ("preparing", "held"),
    }


async def owned_in(session, *, subject, preparation_id=None, request_key=None):
    identity, user = await _linked_owner(session, subject)
    stmt = select(VideoRefPreparation).where(
        VideoRefPreparation.identity_id == identity, VideoRefPreparation.user_id == user.id
    )
    stmt = (
        stmt.where(VideoRefPreparation.id == preparation_id)
        if preparation_id is not None
        else stmt.where(VideoRefPreparation.request_key == request_key)
    )
    row = await session.scalar(stmt.with_for_update())
    if row is None:
        raise AdmissionError("Preparation unavailable")
    return row


async def prepare_in(session, runtime, *, subject, model, media_id, request_key):
    identity, user = await _linked_owner(session, subject)
    if (
        model not in MODELS
        or not TOKEN.fullmatch(request_key)
        or not real_scope_allowed(runtime, subject)
    ):
        raise AdmissionError("Invalid preparation")
    prior = await session.scalar(
        select(VideoRefPreparation).where(
            VideoRefPreparation.identity_id == identity,
            VideoRefPreparation.request_key == request_key,
        )
    )
    if prior:
        if (
            prior.user_id != user.id
            or prior.model != model
            or prior.media_id != media_id
            or row_scope(prior) != runtime.scope
        ):
            raise AdmissionError("Preparation conflict")
        return prior
    # A new key may not silently replace an ambiguous or prepared transfer.
    active = await session.scalar(
        select(VideoRefPreparation.id)
        .where(
            VideoRefPreparation.identity_id == identity,
            VideoRefPreparation.user_id == user.id,
            VideoRefPreparation.model == model,
            VideoRefPreparation.media_id == media_id,
            VideoRefPreparation.used_quote_id.is_(None),
            VideoRefPreparation.state.in_(("pending", "preparing", "held", "prepared")),
            VideoRefPreparation.expires_at > now() + ACTIVE_MINIMUM,
        )
        .limit(1)
    )
    if active:
        raise AdmissionError("Preparation conflict")
    refs = await verify_refs_in(
        session, runtime.storage, subject=subject, user_id=user.id, media_ids=[media_id]
    )
    descriptor = refs[0]
    if runtime.real:
        descriptor = {
            **descriptor,
            SCOPE_FIELD: runtime.scope,
            OWNER_FIELD: _hash({"identity_id": identity, "user_id": user.id, "media_id": media_id}),
        }
    row = VideoRefPreparation(
        id=str(uuid.uuid4()),
        identity_id=identity,
        user_id=user.id,
        model=model,
        media_id=media_id,
        request_key=request_key,
        descriptor=descriptor,
        state="pending",
        expires_at=now() + runtime.ttl,
    )
    session.add(row)
    await session.flush()
    return row


async def cancel_in(session, *, subject, preparation_id, runtime=None):
    row = await owned_in(session, subject=subject, preparation_id=preparation_id)
    if runtime is not None:
        require_scope(runtime, row)
    if row.used_quote_id is not None:
        raise AdmissionError("Preparation conflict")
    if row.state not in ("failed", "expired"):
        row.state = "cancelled"
    await session.flush()
    return row


async def _claim_preparation(factory, runtime, *, reconcile=False):
    # Lock identity then preparation, same order as API. Claim persists before I/O.
    async with factory.begin() as s:
        states = ("preparing", "held") if reconcile else ("pending",)
        scope_column = VideoRefPreparation.descriptor[SCOPE_FIELD].as_string()
        scope_filter = (
            scope_column == runtime.scope
            if runtime.real
            else or_(scope_column.is_(None), scope_column == runtime.scope)
        )
        candidate = await s.scalar(
            select(VideoRefPreparation)
            .where(VideoRefPreparation.state.in_(states), scope_filter)
            .order_by(VideoRefPreparation.created_at, VideoRefPreparation.id)
            .limit(1)
        )
        if not candidate:
            return None
        from db.models import PlatformIdentity

        identity = await s.get(PlatformIdentity, candidate.identity_id)
        if identity is None:
            return None
        try:
            row = await owned_in(s, subject=identity.subject, preparation_id=candidate.id)
            await s.refresh(row)
        except AdmissionError:
            return None
        if (
            row.state not in states
            or row_scope(row) != runtime.scope
            or not real_scope_allowed(runtime, identity.subject)
        ):
            return None
        if not reconcile and not may_start(identity.subject, row.model):
            row.state = "failed"
            return None
        if row.expires_at <= now() + ACTIVE_MINIMUM:
            row.state = "expired"
            return None
        try:
            refs = await verify_refs_in(
                s,
                runtime.storage,
                subject=identity.subject,
                user_id=row.user_id,
                media_ids=[row.media_id],
            )
            if refs != [media_descriptor(row)]:
                raise AdmissionError("Preparation unavailable")
        except AdmissionError:
            row.state = "failed"
            return None
        row.state = "held" if reconcile else "preparing"
        return row.id, row.user_id, adapter_descriptor(row), row.model


async def run_preparation_once(factory, runtime, *, enabled=False, reconcile=False):
    if not enabled or runtime is None:
        return "disabled"
    claim = await _claim_preparation(factory, runtime, reconcile=reconcile)
    if claim is None:
        return "idle"
    prep_id, user_id, descriptor, model = claim
    proof = None
    rejected = False
    try:
        if reconcile:
            proof = await runtime.adapter.observe(prep_id, descriptor, model)
        else:
            file = await asyncio.to_thread(
                runtime.storage.media_runtime.storage.open_verified,
                user_id,
                descriptor["sha256"],
                descriptor["size_bytes"],
            )
            with file:
                proof = await runtime.adapter.prepare(prep_id, descriptor, model, file)
    except PreparationRejected:
        rejected = True
    except Exception:
        # No retry of prepare, not even after an uncertain ticket/PUT.
        pass
    async with factory.begin() as s:
        row = await s.get(VideoRefPreparation, prep_id, with_for_update=True)
        if row.state not in ("preparing", "held") or row_scope(row) != runtime.scope:
            return row.state
        if row.expires_at <= now() + ACTIVE_MINIMUM:
            row.state = "expired"
        elif rejected:
            row.state = "failed"
        elif proof is None:
            row.state = "held"
        else:
            try:
                row.proof = verified_proof(runtime, row, proof)
                row.expires_at = min(
                    row.expires_at, datetime.fromisoformat(row.proof["expires_at"])
                )
                row.state = "prepared"
            except AdmissionError:
                row.state = "failed"
        return row.state


def wire_payload(model, prompt, url):
    if not LABEL.search(prompt) or ANY_REFERENCE.search(LABEL.sub("", prompt)):
        raise AdmissionError("Invalid reference prompt")
    contract = CONTRACTS[model]
    if len(prompt.encode("utf-8")) > contract.max_prompt_bytes or (
        contract.max_prompt_chars is not None and len(prompt) > contract.max_prompt_chars
    ):
        raise AdmissionError("Canonical prompt too long")
    if model == "happywan":
        payload = build_happywan_payload(
            {
                "model": model,
                "scenario": "reference",
                "prompt": prompt,
                "resolution": "480p",
                "duration": 4,
                "aspect_ratio": "9:16",
                "generate_audio": False,
                "n": 1,
                "image_urls": [url],
            }
        )
    else:
        payload = build_seedance_payload(
            model=SEEDANCE_PROVIDER_MODEL,
            mode="reference",
            prompt=prompt,
            resolution="480p",
            duration=4,
            aspect_ratio="9:16",
            image_urls=[url],
            extra={"generate_audio": False},
        )
        payload["model"] = SEEDANCE_PROVIDER_MODEL
    if payload["prompt"] != prompt:
        raise AdmissionError("Invalid reference prompt")
    return payload


async def _validate_prepared(session, runtime, *, subject, row, model, media_id, allow_used=None):
    if runtime.real:
        raise AdmissionError("Preparation unavailable")
    require_scope(runtime, row)
    if row.model != model or row.media_id != media_id:
        raise AdmissionError("Preparation unavailable")
    if row.state == "expired" or row.expires_at <= now() + ACTIVE_MINIMUM:
        raise AdmissionError("Preparation expired")
    if row.state != "prepared":
        raise AdmissionError("Preparation unavailable")
    if row.used_quote_id is not None and row.used_quote_id != allow_used:
        raise AdmissionError("Preparation conflict")
    proof = checked_proof(row, row.proof)
    refs = await verify_refs_in(
        session, runtime.storage, subject=subject, user_id=row.user_id, media_ids=[media_id]
    )
    if refs != [row.descriptor]:
        raise AdmissionError("Preparation unavailable")
    return proof


async def quote_ref_in(
    session, runtime, *, subject, model, media_id, preparation_id, prompt, enabled=False
):
    _gate(session, enabled)
    if runtime.real:
        raise AdmissionError("Preparation unavailable")
    row = await owned_in(session, subject=subject, preparation_id=preparation_id)
    proof = await _validate_prepared(
        session, runtime, subject=subject, row=row, model=model, media_id=media_id
    )
    # Persist only opaque preparation + exact descriptor and proof hash in quote.
    # No read URL in quote/job/recipe; worker compiles the isolated provider snapshot.
    prompt = prompt.strip()
    wire_payload(model, prompt, proof["verified_read_url"])
    cost_id, credits = await _price(session, row.user_id, model=model)
    frozen = {
        "revision": REVISION,
        "provider": "neironych",
        "refs": [row.descriptor],
        "payload": {"model": model, "prompt": prompt},
        "billing": _video_billing(cost_id, credits, model),
        MARKER: {
            "subject": subject,
            "preparation_id": row.id,
            "media_id": media_id,
            "proof_hash": _hash(proof),
        },
    }
    quote = CanonicalQuote(
        id=str(uuid.uuid4()),
        user_id=row.user_id,
        identity_id=row.identity_id,
        payload=frozen,
        payload_hash=_hash(frozen),
        cost_id=cost_id,
        credits=credits,
        expires_at=min(now() + QUOTE_TTL, row.expires_at - ACTIVE_MINIMUM),
    )
    session.add(quote)
    await session.flush()
    return quote


async def validate_ref_quote(session, runtime, quote, *, subject, user_id, worker=False):
    if runtime.real:
        raise AdmissionError("Preparation unavailable")
    marker = quote.payload.get(MARKER)
    if (
        not isinstance(marker, dict)
        or set(marker) != {"subject", "preparation_id", "media_id", "proof_hash"}
        or marker["subject"] != subject
    ):
        raise AdmissionError("Preparation unavailable")
    row = await owned_in(session, subject=subject, preparation_id=marker["preparation_id"])
    payload = quote.payload["payload"]
    proof = await _validate_prepared(
        session,
        runtime,
        subject=subject,
        row=row,
        model=payload["model"],
        media_id=marker["media_id"],
        allow_used=quote.id if worker else None,
    )
    if (
        row.user_id != user_id
        or row.identity_id != quote.identity_id
        or quote.payload.get("refs") != [row.descriptor]
        or _hash(proof) != marker["proof_hash"]
        or (worker and row.used_quote_id != quote.id)
        or set(payload) != {"model", "prompt"}
    ):
        raise AdmissionError("Preparation unavailable")
    wire = wire_payload(payload["model"], payload["prompt"], proof["verified_read_url"])
    return row, wire
